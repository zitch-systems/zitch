/* zitch.ng: the short videos, in a viewer that works like WhatsApp's own for Status updates.
 *
 * The circles (.story) are the list; any other link with data-video opens the viewer at that video.
 * Without this script the links open the files. People here pay for their data: nothing is fetched
 * before somebody presses, after that only the video on show, and closing it stops the download.
 * Nothing is stored and nothing is counted.
 */
(function () {
  'use strict';

  const { calm } = window.Zitch || {};
  const list = [...document.querySelectorAll('.story')].map(a => ({
    id: a.dataset.video, link: a, title: a.textContent.trim(), round: a.querySelector('img').src, file: a.href.replace(/\.mp4$/, '')
  }));
  if (!calm || !list.length || !window.HTMLDialogElement) return;
  document.querySelectorAll('a[data-video]').forEach(a => a.setAttribute('aria-haspopup', 'dialog'));

  const SHAPES = {
    play: 'M8 5.2v13.6L19 12z',
    pause: 'M7 5h3.5v14H7zM13.5 5H17v14h-3.5z',
    close: 'M6.4 5 5 6.4l5.6 5.6L5 17.6 6.4 19l5.6-5.6 5.6 5.6 1.4-1.4-5.6-5.6L19 6.4 17.6 5 12 10.6z',
    back: 'M14.5 5.5 8 12l6.5 6.5L16 17l-5-5 5-5z',
    next: 'M9.5 5.5 16 12l-6.5 6.5L8 17l5-5-5-5z',
    on: 'M3 9.3v5.4h3.6l4.9 4.3V5L6.6 9.3zM15.1 7.9a5.8 5.8 0 0 1 0 8.2l-1.3-1.3a4 4 0 0 0 0-5.6zM17.8 5.2a9.6 9.6 0 0 1 0 13.6l-1.3-1.3a7.8 7.8 0 0 0 0-11z',
    off: 'M3 9.3v5.4h3.6l4.9 4.3V5L6.6 9.3zM15.6 8.5l2.3 2.3 2.3-2.3 1.2 1.2-2.3 2.3 2.3 2.3-1.2 1.2-2.3-2.3-2.3 2.3-1.2-1.2 2.3-2.3-2.3-2.3z'
  };
  const CHAT = 'https://wa.me/2349062831750?text=Hi';

  let box, film, words, stage, bars, face, name, sound, run, after; // the parts of the viewer
  let only = {};                       // and those that show in one state only
  let at = 0, from = null, opened = 0, last = null; // the video on show, what was pressed to open the viewer and when, and the click that closed it
  let press = null, moved = false;     // a finger (or the mouse) on the picture, and whether it was more than a tap
  let quiet = false;                   // the visitor's own choice about the sound
  let stuck = false, slow, emptying, frame;
  let entry = false, leaving = false;  // our place in the history, and a step back that has not arrived yet

  /* ---- building blocks ---- */
  const el = (tag, cls, ...kids) => {
    const n = document.createElement(tag);
    n.className = cls;
    n.append(...kids);
    return n;
  };
  const draw = (tag, at, ...kids) => {
    const n = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.keys(at).forEach(k => n.setAttribute(k, at[k]));
    n.append(...kids);
    return n;
  };
  const button = (cls, label, act) => {
    const b = el('button', cls, label);
    b.type = 'button';
    b.addEventListener('click', act);
    return b;
  };
  // A button that is only a picture, with its name for screen readers.
  const dress = (b, shape, label) => {
    if (b.getAttribute('aria-label') === label) return b;
    b.setAttribute('aria-label', label);
    b.replaceChildren(draw('svg', { viewBox: '0 0 24 24', 'aria-hidden': 'true' }, draw('path', { d: SHAPES[shape] })));
    return b;
  };

  function build() {
    film = el('video', '');
    ['playsinline', 'disablepictureinpicture', 'disableremoteplayback'].forEach(k => film.setAttribute(k, ''));
    'play playing pause waiting canplay seeked ended error progress volumechange'.split(' ').forEach(k => film.addEventListener(k, look));

    bars = el('div', 'vid-bars', ...list.map(() => el('i', '', el('b', ''))));
    bars.setAttribute('role', 'img');
    face = el('img', '');
    face.alt = '';
    name = el('h2', 'vid-name');
    name.id = 'vid-name';
    name.setAttribute('aria-live', 'polite');
    sound = button('vid-btn', '', hush);
    run = button('vid-btn', '', toggle);
    run.autofocus = true;

    after = button('btn btn-s vid-next', '', ahead);
    const big = dress(button('vid-btn vid-big', '', toggle), 'play', 'Play');
    big.tabIndex = -1; // the same as the button at the top, for a finger
    big.setAttribute('aria-hidden', 'true');
    const fail = el('div', 'vid-fail', el('p', '', 'This video didn’t load. Check your connection, then try again.'), button('btn btn-s', 'Try again', start));
    fail.setAttribute('role', 'alert');
    const end = el('div', 'vid-end', after, button('btn btn-s', 'Watch again', restart));
    only = { pause: big, end, fail };
    stage = el('div', 'vid-stage', el('div', 'vid-film', film, el('i', 'vid-spin'), big, end, fail),
      dress(button('vid-btn vid-go', '', back), 'back', 'Back'), dress(button('vid-btn vid-go', '', ahead), 'next', 'Next'));
    stage.addEventListener('pointerdown', down);
    stage.addEventListener('pointermove', drag);
    ['pointerup', 'pointercancel'].forEach(k => stage.addEventListener(k, up));
    stage.addEventListener('click', tap);

    const chat = el('a', 'btn btn-wa vid-chat', draw('svg', { 'aria-hidden': 'true' }, draw('use', { href: '#i-wa' })), 'Start a chat');
    Object.assign(chat, { href: CHAT, target: '_blank', rel: 'noopener' });
    const shut = dress(button('vid-btn', '', () => box.close()), 'close', 'Close');
    box = el('dialog', 'vid', bars, el('div', 'vid-head', face, name, el('div', 'vid-tools', sound, run, shut)), stage, chat);
    box.setAttribute('aria-labelledby', name.id);
    // Many people double-click everything. The second click is not meant for the viewer.
    box.addEventListener('click', e => { if (e.timeStamp - opened < 400) { e.preventDefault(); e.stopImmediatePropagation(); } }, true);
    box.addEventListener('close', closed);
    box.addEventListener('click', e => { if (e.target === box) box.close(); }); // the dark space around it
    box.addEventListener('click', e => { if (!box.open) last = e; });
    box.addEventListener('mousedown', e => e.preventDefault()); // the keyboard stays on play and pause
    document.body.append(box);
  }

  // The page behind stays where it is, also where its scrollbar takes up room, and a phone's own bar gets the viewer's colour.
  const page = document.documentElement, tint = document.querySelector('meta[name="theme-color"]') || {}, light = tint.content;
  const still = on => {
    Object.assign(page.style, { paddingRight: on ? `${window.innerWidth - page.clientWidth}px` : '', overflow: on ? 'hidden' : '' });
    tint.content = on ? '#04110f' : light;
  };

  /* ---- what is on show ---- */
  function open(i, link) {
    if (!box) build();
    clearTimeout(emptying);
    from = link;
    opened = performance.now();
    // It grows out of what was pressed, and goes back into it.
    const r = (link.querySelector('.story-ring') || link).getBoundingClientRect();
    box.style.setProperty('--x', `${r.left + r.width / 2}px`);
    box.style.setProperty('--y', `${r.top + r.height / 2}px`);
    still(true);
    loose();
    box.showModal();
    if (!entry && !leaving) enter();
    show(i);
  }

  // With less movement it opens on the cover and waits. A second try goes on from the time where the first one stopped.
  function show(i, time) {
    const s = list[at = i];
    stuck = false;
    s.link.classList.add('seen');
    face.src = s.round;
    name.textContent = s.title;
    bars.setAttribute('aria-label', `Video ${i + 1} of ${list.length}`);
    [...bars.children].forEach((b, n) => { b.firstChild.style.transform = `scaleX(${n < i ? 1 : 0})`; });
    const then = following();
    after.hidden = !then;
    if (then) after.textContent = `Next: ${then.title}`;
    film.poster = s.file + '.webp';
    // A new track for each video: the last caption of an old one would stay on the screen.
    film.replaceChildren(words = Object.assign(el('track', ''), { kind: 'captions', srclang: 'en', label: 'English', src: s.file + '.vtt' }));
    film.muted = quiet;
    film.preload = calm.matches ? 'none' : 'auto';
    film.src = s.file + '.mp4';
    if (film.currentTime !== (time || 0)) film.currentTime = time || 0; // only if it has to: some browsers drop the cover then
    if (calm.matches && time === undefined) look();
    else start();
  }

  function start() {
    if (stuck || film.error) return show(at, film.currentTime);
    film.play().catch(e => {
      // Anything else is a newer press, or an error that the video reports itself.
      if (e.name !== 'NotAllowedError') return;
      if (!film.muted) { film.muted = true; start(); } // no sound allowed: play without it
      look();
    });
    look();
  }

  const following = () => list[at + 1] || list.find(s => !s.link.classList.contains('seen'));
  const ahead = () => { const s = following(); if (s) show(list.indexOf(s)); else box.close(); };
  const restart = () => { film.currentTime = 0; start(); };
  const back = () => { if (at && film.currentTime < 2) show(at - 1); else restart(); };
  const toggle = () => { if (film.paused) start(); else { film.pause(); look(); } };
  const hush = () => { quiet = film.muted = !film.muted; look(); };

  // Everything on the screen follows from what the video says about itself.
  function look() {
    if (!box.open) return;
    const state = stuck || film.error ? 'fail' : film.ended ? 'end' : press && press.ran ? 'hold' : film.paused ? 'pause' : film.readyState > 2 ? 'play' : 'wait';
    const goes = /play|wait|hold/.test(state);
    box.dataset.state = state;
    Object.keys(only).forEach(k => { only[k].hidden = k !== state; });
    dress(run, goes ? 'pause' : 'play', goes ? 'Pause' : 'Play');
    dress(sound, film.muted ? 'off' : 'on', film.muted ? 'Turn sound on' : 'Turn sound off');
    words.track.mode = film.muted ? 'showing' : 'disabled'; // disabled: not even fetched
    clearTimeout(slow);
    if (state === 'wait') slow = setTimeout(() => { stuck = true; film.pause(); look(); }, 20000); // nothing has arrived for so long
    cancelAnimationFrame(frame);
    fill();
  }
  function fill() {
    bars.children[at].firstChild.style.transform = `scaleX(${film.ended ? 1 : film.currentTime / film.duration || 0})`;
    if (box.dataset.state === 'play') frame = requestAnimationFrame(fill);
  }

  /* ---- fingers and the mouse: tap, hold, swipe ---- */
  // Made larger with two fingers, one finger moves the picture about, as everywhere else.
  const view = window.visualViewport, large = () => Boolean(view) && view.scale > 1.01;
  const loose = () => { if (box) box.style.touchAction = large() ? 'auto' : ''; };
  if (view) view.addEventListener('resize', loose);
  function down(e) {
    if (e.button || !e.isPrimary || large() || e.target.closest('button')) return;
    stage.setPointerCapture(e.pointerId);
    press = { id: e.pointerId, x: e.clientX, y: e.clientY, time: e.timeStamp, ran: !film.paused };
    film.pause();
  }
  function drag(e) {
    if (!press || e.pointerId !== press.id) return; // another finger
    const x = e.clientX - press.x, y = e.clientY - press.y;
    if (!press.way && Math.hypot(x, y) > 10) press.way = Math.abs(x) > Math.abs(y) ? 'x' : 'y';
    if (press.way === 'y' && e.pointerType === 'touch') pull(Math.max(0, y));
  }
  // The viewer follows the finger down, and gets smaller on the way.
  const pull = y => Object.assign(box.style, y ? { translate: `0 ${y}px`, scale: 1 - y / 1600, borderRadius: '28px', transition: 'none' } : { translate: '', scale: '', borderRadius: '', transition: '' });
  function up(e) {
    if (!press || e.pointerId !== press.id) return;
    const { x, y, time, ran, way } = press, dx = e.clientX - x, dy = e.clientY - y, long = e.timeStamp - time;
    press = null;
    moved = Boolean(way) || long > 250;
    pull(0);
    if (e.type === 'pointerup' && e.pointerType === 'touch') {
      if (way === 'y' && (dy > 110 || (dy > 40 && dy / long > .5))) return box.close();
      if (way === 'x' && Math.abs(dx) > 50) return dx < 0 ? ahead() : show(Math.max(0, at - 1));
    }
    if (ran && !document.hidden) start();
  }
  function tap(e) {
    if (moved || e.target.closest('button')) return;
    const r = film.getBoundingClientRect();
    if (e.clientX < r.left + r.width / 4) back(); else ahead();
  }

  document.addEventListener('keydown', e => {
    if (!box || !box.open || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.repeat && e.key === 'Enter') return e.preventDefault(); // kept down, it would press the button again and again
    const act = { ArrowRight: ahead, ArrowLeft: back, m: hush, ' ': e.target.closest('button') ? null : toggle }[e.key.length > 1 ? e.key : e.key.toLowerCase()];
    if (!act) return;
    e.preventDefault();
    if (!e.repeat) act();
  });
  document.addEventListener('visibilitychange', () => { if (box && box.open && document.hidden) film.pause(); });

  /* ---- closing it, and the phone's Back button ---- */
  // On the step back the browser must leave the page alone. With an address like /#fees it would go there, and drop the focus.
  function enter() {
    history.scrollRestoration = 'manual';
    history.pushState({ video: true }, '');
    history.scrollRestoration = 'auto';
    entry = true;
  }
  window.addEventListener('popstate', () => {
    setTimeout(() => { history.scrollRestoration = 'auto'; }); // later: the browser looks at it after this message
    if (leaving) {
      leaving = false;
      if (box && box.open) enter(); // opened again before the step back arrived
    } else if (entry) {
      entry = false;
      box.close();
    } else lost();
  });
  // Forward, or loading the page again while a video was open, leads to a step without a viewer. Back would seem dead there.
  function lost() { if (history.state && history.state.video) { leaving = true; history.back(); } }
  lost();
  function closed() {
    if (box.open) return; // opened again before this message arrived
    film.pause();
    still(false);
    clearTimeout(slow);
    clearTimeout(emptying);
    // Without a source the download stops. A moment later, so that the picture is there while the viewer goes away.
    emptying = setTimeout(() => { film.replaceChildren(); film.removeAttribute('src'); film.load(); }, 300);
    if (entry) {
      entry = false;
      leaving = true;
      history.back();
    }
    from.focus({ preventScroll: true });
  }

  /* ---- the row, and every link with a video ---- */
  // The cross lies over "Start a chat" at the top of the page. The second click of a double click on it, or one tap too many
  // after the last video, is not meant for the page behind.
  ['mousedown', 'click'].forEach(k => document.addEventListener(k, e => {
    if (!last || !e.detail || e.timeStamp - last.timeStamp > 600 || Math.hypot(e.clientX - last.clientX, e.clientY - last.clientY) > 40) return;
    e.preventDefault();
    e.stopImmediatePropagation();
  }, true));
  // By keyboard a circle at the edge comes in whole. The browser alone leaves it half out of sight.
  const row = list[0].link.closest('.stories');
  row.addEventListener('focusin', ({ target }) => {
    const a = target.getBoundingClientRect(), b = row.getBoundingClientRect();
    if (target.matches(':focus-visible')) row.scrollLeft += Math.max(0, a.right + 20 - b.right) + Math.min(0, a.left - 20 - b.left);
  });
  document.addEventListener('click', e => {
    const link = e.target.closest('a[data-video]'), i = link ? list.findIndex(s => s.id === link.dataset.video) : -1;
    if (i < 0 || e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    open(i, link);
    e.preventDefault(); // not earlier: if a very old browser stumbles above, the link still opens the file
  });
})();

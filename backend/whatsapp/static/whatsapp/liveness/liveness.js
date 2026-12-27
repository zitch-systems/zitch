/*
 * Zitch active liveness for Tier 2: look straight, then turn the head to
 * either side.
 *
 * Runs entirely on the customer's device with MediaPipe FaceLandmarker
 * (vendored next to this file, served by our own static host, so the page's
 * `script-src 'nonce-…'` and `connect-src 'self'` still hold). Nothing here
 * talks to a server: it guides the moves and hands the page the frames to
 * send, the clearest straight frames (for the bank) and the widest point of
 * each head turn. Our server measures those frames itself before the bank
 * sees anything (wallet/selfie.py), so a page that skipped the moves gains
 * nothing; the bank's face match stays the identity decision.
 *
 * Frames are NOT mirrored (only the preview is): the bank compares them with
 * the photo on the customer's ID, which is not mirrored either.
 *
 * Shared by the WhatsApp face page and the app's in-app check.
 *
 *   ZitchLiveness.load(assets)            -> Promise<landmarker>
 *   ZitchLiveness.session(lm, video, ui)  -> { stop() }
 *       ui.done({ frames: [jpeg, ...], turns: [jpeg, ...] })
 *   ZitchLiveness.stage(document)         -> ui callbacks for the shared markup
 *   ZitchLiveness.wakeLock()              -> { release() }
 *   ZitchLiveness.snapshot(source, w, h, mirror, side) -> JPEG data URL
 *
 * Classic script, no modules: the MediaPipe CommonJS bundle and its WASM
 * loader are added as nonced <script> elements, because MediaPipe's own
 * loader would insert an un-nonced script that a nonce-only CSP refuses.
 */
(function () {
  'use strict';

  // One straight look (the photo for the bank), then one head turn to EITHER
  // side. Until 10 Dec 2026 the page asked for left, right and a smile, but our
  // server only ever measured one turn in any direction (wallet/selfie.py
  // verify_head_turn), and the mirrored preview made "left" and "right" a
  // guessing game. The extra moves refused real customers and stopped nobody.
  var STEPS = ['frontal', 'turn'];
  // Yaw is the nose tip's offset from the middle of the face (between the
  // contour points by the ears), as a share of half the face width. Roughly
  // 1.3 x sin(angle): 0 frontal, 0.4 at ~18 degrees, 0.6 at ~27 degrees.
  // A move needs ~27 degrees: the server's own measure (the nose against the
  // eyes, wallet/selfie.py MIN_TURN) then sees the turn on flatter noses too.
  var TURN = 0.6;
  var TURN_FROM = 0.35;          // turn frames are kept from here ...
  var TURN_MAX = 1.0;            // ... up to ~50 degrees (past it the far eye hides)
  var NUDGE_MS = 1200;           // part of the way for this long: "a little further"
  var FRONTAL = 0.15;
  var EYES_OPEN = 0.45;
  var HOLD_FRAMES = 3;           // a move must hold for this many frames
  var FRONT_MIN_MS = 1200;       // the straight look lasts at least this long
  var FRAME_MS = 60;             // ~16 detections a second at most
  var SNAP_MS = 250;             // at most 4 JPEG encodes a second
  // Match the server's exposure limits. The preview is a guide, never proof.
  var DARK = 40, BRIGHT = 228;
  var LIGHT_INTERVAL_MS = 200;
  var LOST_RESET_MS = 4000;      // face gone this long: start the moves again
  var SLOW_MS = 15000;           // offer timed capture without forcing a switch
  var FRONT_SIDE = 1280;         // straight frames: the photo the bank matches
  // Turn frames are only measured by our server. 640 keeps the short side at
  // 360 px on a 16:9 camera (480 gave 270x480, which the server once refused).
  var TURN_SIDE = 640;
  var TURN_MIN_SHORT = 360;
  var TURN_MAX_SIDE = 960;
  var FRONT_KEEP = 3;            // straight candidates; the server keeps the clearest
  var FRONT_GAP_MS = 400;        // ... from moments at least this far apart
  var TURN_SNAP_MS = 100;
  // Pixels between the eye centres in the photo the bank receives. The server
  // refuses under 36 (wallet/selfie.py MIN_EYE_DISTANCE); asking for 48 here
  // keeps a margin on tall (21:9) and low-resolution (480p) front cameras,
  // where a face that fills the circle can still be too small for the bank.
  var MIN_EYE_PX = 48;

  function now() { return (window.performance && performance.now) ? performance.now() : Date.now(); }

  // Only our own self-hosted liveness files may ever be loaded as scripts or
  // fetched as the model/WASM: same origin, under /static/whatsapp/liveness/.
  // The URLs come from the page's own JSON block, but a script URL must never
  // be trusted just because it was read from the DOM.
  var ASSET_PREFIX = '/static/whatsapp/liveness/';
  function ownAsset(src) {
    var url;
    try { url = new URL(String(src || ''), window.location.href); } catch (e) { return ''; }
    if (url.origin !== window.location.origin) return '';
    if (url.pathname.indexOf(ASSET_PREFIX) !== 0 || url.pathname.indexOf('..') !== -1) return '';
    if (url.search || url.hash) return '';
    return url.origin + url.pathname;
  }

  function addScript(src, nonce) {
    return new Promise(function (resolve, reject) {
      var safe = ownAsset(src);
      if (!safe) { reject(new Error('Refusing to load an unexpected script')); return; }
      var s = document.createElement('script');
      s.src = safe;
      s.nonce = nonce;
      s.async = false;
      s.onload = function () { resolve(); };
      s.onerror = function () { reject(new Error('Could not load ' + src)); };
      document.head.appendChild(s);
    });
  }

  /** MediaPipe takes the WASM loader's global `ModuleFactory` and clears it on
   * every start, successful or not. So the loader is added again before each
   * one: without that, a second start (the CPU fallback after a GPU failure,
   * or a retry after a slow download) always failed with "ModuleFactory not
   * set". The loader only declares `var ModuleFactory`, so it can run twice. */
  function create(vision, assets, delegate) {
    if (window.ModuleFactory) return start(vision, assets, delegate);
    return addScript(assets.loader, assets.nonce).then(function () { return start(vision, assets, delegate); });
  }

  function start(vision, assets, delegate) {
    return vision.FaceLandmarker.createFromOptions(
      // An empty loader path tells MediaPipe the ModuleFactory is already
      // present (we loaded it with the page's nonce).
      { wasmLoaderPath: '', wasmBinaryPath: ownAsset(assets.wasm) },
      {
        baseOptions: { modelAssetPath: ownAsset(assets.model), delegate: delegate },
        runningMode: 'VIDEO',
        numFaces: 2,
        outputFaceBlendshapes: true,
        minFaceDetectionConfidence: 0.5,
        minFacePresenceConfidence: 0.5,
        minTrackingConfidence: 0.5
      }
    ).then(function (lm) {
      // Warm up and prove the delegate actually runs on this device; some GPU
      // drivers create fine and then fail on the first frame.
      var c = document.createElement('canvas');
      c.width = c.height = 64;
      c.getContext('2d').fillRect(0, 0, 64, 64);
      try {
        lm.detectForVideo(c, now());
      } catch (error) {
        try { lm.close(); } catch (ignored) { /* already broken */ }
        throw error;
      }
      return lm;
    });
  }

  var loading = null, scripts = null;

  /** The MediaPipe bundle, added to the page once. A bundle that ran is never
   * added again (its top-level names would clash); one that failed to download
   * is tried again on the next call. */
  function loadScripts(assets) {
    if (scripts) return scripts;
    // The CommonJS bundle writes its API onto a global `exports`.
    window.exports = {};
    var attempt = scripts = addScript(assets.bundle, assets.nonce).then(function () {
      var vision = window.exports;
      try { delete window.exports; } catch (e) { window.exports = undefined; }
      if (!vision || !vision.FaceLandmarker || !vision.FilesetResolver) throw new Error('bundle');
      return vision.FilesetResolver.isSimdSupported().then(function (simd) {
        // Only the SIMD build is shipped (every current mobile browser has
        // it); older engines take the timed capture instead.
        if (!simd) throw new Error('simd');
        return vision;
      });
    });
    attempt.catch(function () { if (scripts === attempt) scripts = null; });
    return scripts;
  }

  /** Load the self-hosted model once. Rejects on an old browser, a blocked
   * network, no WASM SIMD, or after `timeoutMs`; the page then falls back to
   * a timed capture. A failed load is forgotten, so the next call tries again
   * (the files it already fetched come from the browser cache): on 2 Dec 2026
   * a 30-second limit failed a load that needed two minutes on a slow
   * connection, and every retry on that page then had no model either. */
  function load(assets) {
    if (loading) return loading;
    var attempt = loading = new Promise(function (resolve, reject) {
      if (typeof WebAssembly !== 'object' || !window.Promise || !window.requestAnimationFrame) {
        reject(new Error('unsupported'));
        return;
      }
      var timer = setTimeout(function () { reject(new Error('timeout')); }, assets.timeoutMs || 180000);
      loadScripts(assets).then(function (vision) {
        return create(vision, assets, 'GPU').catch(function () { return create(vision, assets, 'CPU'); });
      }).then(function (lm) {
        clearTimeout(timer);
        resolve(lm);
      }, function (error) {
        clearTimeout(timer);
        reject(error);
      });
    });
    attempt.catch(function () { if (loading === attempt) loading = null; });
    return loading;
  }

  /** A copy of a video frame or image, longest side <= `side` px. Copies are
   * cheap; JPEG encoding waits until the frames are chosen. */
  function grab(source, width, height, side, mirror) {
    var scale = Math.min(1, side / Math.max(width, height));
    var canvas = document.createElement('canvas');
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    var ctx = canvas.getContext('2d');
    if (mirror) { ctx.translate(canvas.width, 0); ctx.scale(-1, 1); }
    ctx.drawImage(source, 0, 0, canvas.width, canvas.height);
    return canvas;
  }

  /** Long side for a head-turn frame: TURN_SIDE, raised so the SHORT side is at
   * least TURN_MIN_SHORT on tall cameras (21:9 at 640 long is only 274 wide),
   * never above TURN_MAX_SIDE. Never larger than the camera frame itself. */
  function turnSide(width, height) {
    var long = Math.max(width, height), short = Math.min(width, height) || 1;
    return Math.min(TURN_MAX_SIDE, Math.max(TURN_SIDE, Math.round(TURN_MIN_SHORT * long / short)));
  }

  /** JPEG of a video frame or image, longest side <= `side` (default 1280) px. */
  function snapshot(source, width, height, mirror, side) {
    return grab(source, width, height, side || FRONT_SIDE, mirror).toDataURL('image/jpeg', 0.85);
  }

  function blend(shapes) {
    var out = {};
    var list = shapes && shapes.categories;
    if (!list) return out;
    for (var i = 0; i < list.length; i++) out[list[i].categoryName] = list[i].score;
    return out;
  }

  /** Geometry of one face, in the frame's normalised coordinates. The frame is
   * NOT mirrored (only the preview is), so the subject's left is image right. */
  function measure(points, shapes, vw, vh) {
    var minX = 1, maxX = 0, minY = 1, maxY = 0;
    for (var i = 0; i < points.length; i++) {
      var p = points[i];
      if (p.x < minX) minX = p.x;
      if (p.x > maxX) maxX = p.x;
      if (p.y < minY) minY = p.y;
      if (p.y > maxY) maxY = p.y;
    }
    var nose = points[1];
    var a = points[234].x, b = points[454].x;
    var left = Math.min(a, b), right = Math.max(a, b);
    var half = (right - left) / 2 || 1e-6;
    // > 0: the nose moved toward image right, i.e. the customer turned to
    // THEIR left (which is screen-left in the mirrored preview).
    var yaw = (nose.x - (left + right) / 2) / half;
    var eyeY = (points[33].y + points[263].y) / 2;
    var chinY = points[152].y;
    var pitch = (nose.y - eyeY) / ((chinY - eyeY) || 1e-6);
    var s = blend(shapes);
    // Eye centres (corner midpoints), in pixels of the photo sent to the bank.
    var bank = Math.min(1, FRONT_SIDE / Math.max(vw, vh));
    var rx = (points[33].x + points[133].x) / 2 * vw, ry = (points[33].y + points[133].y) / 2 * vh;
    var lx = (points[263].x + points[362].x) / 2 * vw, ly = (points[263].y + points[362].y) / 2 * vh;
    var eyePx = Math.sqrt((rx - lx) * (rx - lx) + (ry - ly) * (ry - ly)) * bank;
    // The circle shows the centre square of the frame (object-fit: cover).
    var side = Math.min(vw, vh);
    var ox = (vw - side) / 2 / vw, oy = (vh - side) / 2 / vh;
    var sx = vw / side, sy = vh / side;
    return {
      yaw: yaw,
      pitch: pitch,
      smile: ((s.mouthSmileLeft || 0) + (s.mouthSmileRight || 0)) / 2,
      blink: Math.max(s.eyeBlinkLeft || 0, s.eyeBlinkRight || 0),
      // Face box in frame pixels, for the brightness sample.
      box: { x: minX * vw, y: minY * vh, w: (maxX - minX) * vw, h: (maxY - minY) * vh },
      // Centre and width relative to the visible circle (0..1).
      cx: ((minX + maxX) / 2 - ox) * sx,
      cy: ((minY + maxY) / 2 - oy) * sy,
      w: (maxX - minX) * sx,
      eyePx: eyePx
    };
  }

  var lumaCanvas = null;
  function faceLuma(video, box) {
    try {
      if (!lumaCanvas) { lumaCanvas = document.createElement('canvas'); lumaCanvas.width = lumaCanvas.height = 24; }
      var ctx = lumaCanvas.getContext('2d', { willReadFrequently: true });
      var x = Math.max(0, box.x), y = Math.max(0, box.y);
      var w = Math.min(video.videoWidth - x, box.w), h = Math.min(video.videoHeight - y, box.h);
      if (w < 4 || h < 4) return -1;
      ctx.drawImage(video, x, y, w, h, 0, 0, 24, 24);
      var d = ctx.getImageData(0, 0, 24, 24).data, sum = 0;
      for (var i = 0; i < d.length; i += 4) sum += 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
      return sum / (d.length / 4);
    } catch (e) {
      return -1;
    }
  }

  var GLARE_HINT = 'Step out of direct light so we can see your face.';

  // Without landmarks (timed capture or no face yet) sample the centre of
  // the preview. If pixel reads are unavailable, leave the check to the server.
  function exposure(video, box) {
    var w = video.videoWidth, h = video.videoHeight;
    var level = faceLuma(video, box || { x: w * 0.3, y: h * 0.25, w: w * 0.4, h: h * 0.5 });
    if (level < 0) return '';
    if (level < DARK) return 'dark';
    return level > BRIGHT ? 'bright' : '';
  }

  // Timed capture, when the model cannot load. Offer the camera app if
  // the preview stays unusable. A closed or restarted camera owns no UI.
  async function waitForLight(video, ui, stale) {
    for (var i = 0; i <= 20 && !stale(); i++) {
      var light = exposure(video);
      ui.dark(light === 'dark');
      ui.hint(light === 'bright' ? GLARE_HINT : '');
      if (!light) return true;
      if (i < 20) await new Promise(function (resolve) { setTimeout(resolve, 250); });
    }
    return false;
  }

  /**
   * Guide the customer through the moves on a playing <video>.
   * ui: { step(doneCount, name), prompt(name), hint(text|''), dark(bool),
   *       done(dataUrl), error(err), slow() } - every callback optional.
   */
  function session(lm, video, ui) {
    var call = function (name) {
      var fn = ui && ui[name];
      if (typeof fn === 'function') fn.apply(null, Array.prototype.slice.call(arguments, 1));
    };
    var stopped = false, raf = 0;
    var step = 0, hold = 0, frontHold = 0, errors = 0;
    var lastRun = 0, lastVideoTime = -1, lastTs = 0, lastSeen = now(), lastLuma = -Infinity, lastSnap = 0;
    var lastTurnSnap = 0, partSince = 0, stepSince = now();
    var started = now(), slowSent = false, light = '', hint = '';
    // Straight candidates ({score, t, canvas}) and, per side, the widest turn
    // ({amount, peak, steady}: steady is the first frame past TURN).
    var fronts = [], turned = { left: null, right: null };

    function setHint(text) {
      if (text !== hint) { hint = text; call('hint', text); }
    }

    function reset() {
      step = 0; hold = 0; frontHold = 0; partSince = 0; stepSince = now();
      fronts = []; turned = { left: null, right: null };
      call('step', 0, STEPS[0]);
      call('prompt', STEPS[0]);
    }

    // Keep up to FRONT_KEEP straight frames from different moments: a better
    // frame replaces one taken close to it, or else the weakest.
    function keepFront(score, t) {
      var slot = -1, i;
      for (i = 0; i < fronts.length; i++) {
        if (Math.abs(fronts[i].t - t) < FRONT_GAP_MS) {
          slot = score > fronts[i].score + 0.02 ? i : -2;
          break;
        }
      }
      if (slot === -1) {
        if (fronts.length < FRONT_KEEP) {
          slot = fronts.length;
        } else {
          var worst = 0;
          for (i = 1; i < fronts.length; i++) if (fronts[i].score < fronts[worst].score) worst = i;
          if (score > fronts[worst].score + 0.02) slot = worst;
        }
      }
      if (slot < 0) return;
      lastSnap = t;
      fronts[slot] = { score: score, t: t, canvas: grab(video, video.videoWidth, video.videoHeight, FRONT_SIDE) };
    }

    // The widest point of each head turn, for the server to measure.
    function keepTurn(side, amount, t) {
      if (amount < TURN_FROM || amount > TURN_MAX) return;
      var held = turned[side] || (turned[side] = { amount: 0, peak: null, steady: null });
      // The first frame past TURN is always kept: a head that crept from 0.58
      // to 0.61 is "not 0.05 wider", and the move could then never complete.
      var first = !held.steady && amount >= TURN;
      if ((!first && amount < held.amount + 0.05) || t - lastTurnSnap < TURN_SNAP_MS) return;
      lastTurnSnap = t;
      held.amount = Math.max(held.amount, amount);
      held.peak = grab(video, video.videoWidth, video.videoHeight, turnSide(video.videoWidth, video.videoHeight));
      if (!held.steady && amount >= TURN) held.steady = held.peak;
    }

    // A frame our server can measure (past TURN, not past TURN_MAX) is held.
    function turnKept() {
      return !!((turned.left && turned.left.steady) || (turned.right && turned.right.steady));
    }

    function chosenFrames() {
      var frames = fronts.slice().sort(function (a, b) { return b.score - a.score; })
        .map(function (front) { return front.canvas.toDataURL('image/jpeg', 0.85); });
      var turns = [];
      ['left', 'right'].forEach(function (side) {
        var held = turned[side];
        if (!held) return;
        if (held.steady && held.steady !== held.peak) turns.push(held.steady.toDataURL('image/jpeg', 0.8));
        if (held.peak) turns.push(held.peak.toDataURL('image/jpeg', 0.8));
      });
      return { frames: frames, turns: turns };
    }

    function finish() {
      stopped = true;
      if (raf) cancelAnimationFrame(raf);
      call('step', STEPS.length, 'done');
      call('prompt', 'done');
      call('done', chosenFrames());
    }

    function analyse(result, t) {
      var faces = (result && result.faceLandmarks) || [];
      var m = faces.length === 1
        ? measure(faces[0], result.faceBlendshapes && result.faceBlendshapes[0], video.videoWidth, video.videoHeight)
        : null;
      if (t - lastLuma >= LIGHT_INTERVAL_MS) {
        lastLuma = t;
        var nextLight = exposure(video, m && m.box);
        if (nextLight !== light) {
          light = nextLight;
          call('dark', light === 'dark');
        }
      }
      if (!m || light) {
        hold = frontHold = partSince = 0;
        if (light === 'dark') setHint('');
        else if (light === 'bright') setHint(GLARE_HINT);
        else if (faces.length > 1) setHint('Only your face should be in the circle');
        else setHint(t - lastSeen > 1200 ? 'Keep your face inside the circle' : '');
        // Never advance or keep new frames in unusable light. After a long
        // interruption take both photos again, so they belong to one attempt.
        if (t - lastSeen > LOST_RESET_MS && (step > 0 || fronts.length)) reset();
        return;
      }
      lastSeen = t;
      var sized = m.w >= 0.22 && m.w <= 0.95;
      // Turning shrinks the eye distance as seen by the camera, so only the
      // straight photo (the one the bank gets) is held to MIN_EYE_PX.
      var near = sized && (Math.abs(m.yaw) >= FRONTAL || m.eyePx >= MIN_EYE_PX);
      var centred = Math.abs(m.cx - 0.5) < 0.22 && Math.abs(m.cy - 0.5) < 0.25;
      var want = STEPS[step];
      var toward = want === 'turn' ? Math.abs(m.yaw) : 0;
      partSince = toward >= TURN_FROM && toward < TURN ? (partSince || t) : 0;
      // A face that is too large also fails 'near'. Check it first.
      if (m.w > 0.95) setHint('Move back a little so your whole face fits.');
      else if (!near) setHint('Move a little closer');
      // Past ~50 degrees the far eye hides and our server cannot measure the
      // frame: ask for less, rather than ending the move with nothing to send.
      else if (toward > TURN_MAX) setHint('Too far. Turn back a little');
      else if (partSince && t - partSince > NUDGE_MS) setHint('Turn a little further');
      // Turning moves the face off centre; only nudge when not mid-turn.
      else if (!centred && toward < TURN_FROM) setHint('Centre your face in the circle');
      else if (want === 'frontal' && Math.abs(m.yaw) >= FRONTAL) setHint('Look straight at the camera');
      else if (want === 'frontal' && (m.pitch <= 0.2 || m.pitch >= 0.75)) setHint('Hold the phone at eye level and keep your chin level.');
      else if (want === 'frontal' && m.blink >= EYES_OPEN) setHint('Keep your eyes open');
      else if (want === 'turn' && toward >= TURN) setHint('Hold there for a moment.');
      else setHint('');

      // The selfie: the best frontal frames seen while the moves run.
      var frontal = Math.abs(m.yaw) < FRONTAL && m.pitch > 0.2 && m.pitch < 0.75 &&
        m.blink < EYES_OPEN && near && centred;
      frontHold = frontal ? frontHold + 1 : 0;
      if (frontal && frontHold >= 2 && t - lastSnap > SNAP_MS) {
        keepFront(1 - 2.5 * Math.abs(m.yaw) - Math.abs(m.cx - 0.5) - Math.abs(m.cy - 0.5) -
          0.6 * m.blink - 0.3 * m.smile - Math.abs(m.w - 0.55), t);
      }
      if (sized && want === 'turn') keepTurn(m.yaw > 0 ? 'left' : 'right', Math.abs(m.yaw), t);

      if (step < STEPS.length) {
        // The straight look is done once a good straight photo is kept; the
        // turn, once the head is held far enough to either side.
        var ok = want === 'frontal' ? frontal && fronts.length > 0 && t - stepSince >= FRONT_MIN_MS
          : sized && Math.abs(m.yaw) > TURN && Math.abs(m.yaw) <= TURN_MAX && turnKept();
        hold = ok ? hold + 1 : 0;
        if (hold >= HOLD_FRAMES) {
          hold = 0;
          step += 1;
          stepSince = t;
          if (navigator.vibrate) { try { navigator.vibrate(25); } catch (e) { /* optional */ } }
          partSince = 0;
          call('step', step, STEPS[step] || 'frontal');
          call('prompt', STEPS[step] || (fronts.length ? 'done' : 'frontal'));
        }
      }
      if (step >= STEPS.length) {
        if (fronts.length) finish();
        else call('prompt', 'frontal');
      }
    }

    function tick() {
      if (stopped) return;
      raf = requestAnimationFrame(tick);
      var t = now();
      if (!slowSent && t - started > SLOW_MS) { slowSent = true; call('slow'); }
      if (t - lastRun < FRAME_MS || video.readyState < 2 || !video.videoWidth) return;
      if (video.currentTime === lastVideoTime) return;
      lastVideoTime = video.currentTime;
      lastRun = t;
      // MediaPipe needs strictly increasing timestamps.
      var ts = Math.max(t, lastTs + 1);
      lastTs = ts;
      var result;
      try {
        result = lm.detectForVideo(video, ts);
        errors = 0;
      } catch (error) {
        errors += 1;
        if (errors > 5) { stopped = true; call('error', error); }
        return;
      }
      analyse(result, t);
    }

    call('hint', '');
    call('dark', false);
    call('step', 0, STEPS[0]);
    call('prompt', STEPS[0]);
    raf = requestAnimationFrame(tick);
    return {
      stop: function () { stopped = true; if (raf) cancelAnimationFrame(raf); }
    };
  }

  /** Keep the screen awake during the check (guarded; not every browser has it). */
  function wakeLock() {
    var lock = null, wanted = true;
    function get() {
      if (!wanted || !navigator.wakeLock || document.visibilityState !== 'visible') return;
      try {
        navigator.wakeLock.request('screen').then(function (l) {
          if (!wanted) { l.release(); return; }
          lock = l;
        }, function () { /* denied or unsupported */ });
      } catch (e) { /* unsupported */ }
    }
    function visible() { if (document.visibilityState === 'visible') get(); }
    document.addEventListener('visibilitychange', visible);
    get();
    return {
      release: function () {
        wanted = false;
        document.removeEventListener('visibilitychange', visible);
        if (lock) { try { lock.release(); } catch (e) { /* already gone */ } lock = null; }
      }
    };
  }

  var PROMPTS = {
    frontal: 'Look straight at the camera and hold still',
    turn: 'Slowly turn your head to either side. Keep the phone still.',
    done: 'Done — hold on'
  };
  var ARROWS = { frontal: '•', turn: '↔', done: '✓' };

  /** UI callbacks for the shared check-stage markup (_liveness_stage.html). */
  function stage(doc) {
    var $ = function (id) { return doc.getElementById(id); };
    var prompt = $('lv-prompt'), arrow = $('lv-arrow'), hintEl = $('lv-hint'), darkEl = $('lv-dark');
    var stageEl = $('lv-stage');
    var chips = doc.querySelectorAll('[data-lv-step]');
    function toggle(el, on) { if (el) el.classList.toggle('hidden', !on); }
    return {
      step: function (count) {
        for (var i = 0; i < chips.length; i++) {
          var done = i < count;
          chips[i].classList.toggle('done', done);
          chips[i].classList.toggle('current', i === count);
          if (i === count) chips[i].setAttribute('aria-current', 'step');
          else chips[i].removeAttribute('aria-current');
        }
      },
      prompt: function (name) {
        if (prompt) prompt.textContent = PROMPTS[name] || '';
        if (arrow) {
          arrow.textContent = ARROWS[name] || '';
          arrow.className = 'lv-arrow lv-' + name;
        }
        // The ring animation follows the move (liveness.css).
        if (stageEl) stageEl.setAttribute('data-lv-state', name);
      },
      hint: function (text) {
        if (hintEl) hintEl.textContent = text || '';
        toggle(hintEl, !!text);
      },
      dark: function (on) { toggle(darkEl, on); }
    };
  }

  window.ZitchLiveness = {
    STEPS: STEPS,
    load: load,
    session: session,
    snapshot: snapshot,
    waitForLight: waitForLight,
    stage: stage,
    wakeLock: wakeLock,
    TURN: TURN,
    // Exposed for tests of the geometry.
    _measure: measure
  };
})();

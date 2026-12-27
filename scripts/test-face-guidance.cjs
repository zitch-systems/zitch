// Run with node --test scripts/test-face-guidance.cjs. No camera or network.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname,
  '../backend/whatsapp/static/whatsapp/liveness/liveness.js'), 'utf8');

// A synthetic square frame with the landmarks used by measure().
function face(width, yaw) {
  const points = Array.from({ length: 478 }, () => ({ x: 0.5, y: 0.5 }));
  points[234].x -= width / 2;
  points[454].x += width / 2;
  points[1].x += yaw * width / 2;
  points[33] = points[133] = { x: 0.5 - width / 4, y: 0.35 };
  points[263] = points[362] = { x: 0.5 + width / 4, y: 0.35 };
  points[152].y = 0.8;
  return points;
}

function preview() {
  let time = 0, next, result;
  const video = { readyState: 4, videoWidth: 720, videoHeight: 720, currentTime: 0, level: 110 };
  const state = {};
  const ui = Object.fromEntries(['dark', 'hint', 'prompt', 'done'].map(key =>
    [key, value => { state[key] = value; }]));
  ui.slow = () => { state.offered = true; };
  const canvas = () => ({
    getContext: () => ({
      drawImage() {},
      getImageData: () => ({ data: [video.level, video.level, video.level, 255] }),
    }),
    toDataURL: () => 'image',
  });
  const ctx = {
    window: {}, navigator: {}, document: { createElement: canvas },
    performance: { now: () => time },
    requestAnimationFrame(cb) { next = cb; return 1; },
    cancelAnimationFrame() { next = null; },
    setTimeout(cb) { cb(); },
  };
  ctx.window.performance = ctx.performance;
  vm.runInNewContext(source, ctx);
  const lv = ctx.window.ZitchLiveness;
  lv.session({ detectForVideo: () => result }, video, ui);
  function frames(count, { level = 110, width = 0.55, yaw = 0, faces = 1 } = {}) {
    video.level = level;
    result = { faceLandmarks: Array.from({ length: faces }, () => face(width, yaw)) };
    for (let n = 0; n < count && next; n++) {
      time += 100;
      video.currentTime = time / 1000;
      next();
    }
  }
  return { frames, state, video, ui, lv };
}

test('distance advice points the right way and clears when centred', () => {
  const { frames, state } = preview();
  frames(3, { width: 0.98 });
  assert.match(state.hint, /back/);
  frames(3, { width: 0.16 });
  assert.match(state.hint, /closer/);
  frames(3);
  assert.equal(state.hint, '');
});

test('darkness and glare pause capture, then either turn completes the check', () => {
  for (const yaw of [0.7, -0.7]) {
    const { frames, state } = preview();
    frames(16, { level: 10, faces: 0 });
    assert.equal(state.dark, true);
    frames(18, { level: 20 });
    assert.equal(state.prompt, 'frontal');
    frames(18, { level: 248 });
    assert.equal(state.dark, false);
    assert.match(state.hint, /direct light/);
    assert.equal(state.prompt, 'frontal');
    frames(16, { level: 65 });
    assert.equal(state.prompt, 'turn');
    frames(8, { yaw, level: 10 });
    assert.equal(state.done, undefined);
    frames(8, { yaw });
    assert.ok(state.done.frames.length && state.done.turns.length);
  }
});

test('a long interruption requires a fresh straight photo before turning', () => {
  const { frames, state } = preview();
  frames(18);
  assert.equal(state.prompt, 'turn');
  frames(45, { faces: 0 });
  assert.equal(state.prompt, 'frontal');
  frames(9, { yaw: 0.7 });
  assert.equal(state.done, undefined);
});

test('timed photo fallback handles dim light, recovery and cancellation', async () => {
  const { video, lv, ui, state } = preview();
  video.level = 10;
  assert.equal(await lv.waitForLight(video, ui, () => false), false);
  assert.equal(state.dark, true);
  video.level = 120;
  assert.equal(await lv.waitForLight(video, ui, () => true), false);
  assert.equal(state.dark, true);
  assert.equal(await lv.waitForLight(video, ui, () => false), true);
  assert.equal(state.dark, false);
});

test('a stalled customer gets a timed option after 15 seconds without a submission', () => {
  const { frames, state } = preview();
  frames(145, { faces: 0 });
  assert.equal(state.offered, undefined);
  frames(10, { faces: 0 });
  assert.equal(state.offered, true);
  assert.equal(state.done, undefined);
});

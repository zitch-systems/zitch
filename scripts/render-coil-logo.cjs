#!/usr/bin/env node
/**
 * Renders the Zitch logo — the coil's still pose — as one large transparent PNG,
 * the master every icon, favicon and mark is cut from.
 *
 *   source:  landing/assets/zitch-loader.v1.js   (ZitchLoader.drawFrame, p = 0)
 *   output:  assets/brand-source/zitch-coil-master.png
 *
 * p = 0 is the pose the loader rests on and the still Z reduce-motion users see,
 * so the icons, the in-app logo and the loader are one drawing.
 *
 * Dev-only tool — not part of the app build. Needs Playwright + Chromium:
 *   npx --yes -p playwright node scripts/render-coil-logo.cjs
 * then derive every asset from the master:
 *   python3 scripts/build-brand-assets.py
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const SRC = path.join(ROOT, 'landing', 'assets', 'zitch-loader.v1.js');
const OUT = path.join(ROOT, 'assets', 'brand-source', 'zitch-coil-master.png');
const SCALE = 12;   // px per logical unit: the ribbon comes out ~1870 px tall

(async () => {
  const { chromium } = require('playwright');
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.setContent('<!doctype html><html><body></body></html>');
  await page.addScriptTag({ content: fs.readFileSync(SRC, 'utf8') });
  const result = await page.evaluate((k) => {
    const W = 300 * k, H = 400 * k;   // generous box; cropped to the ribbon below
    const canvas = document.createElement('canvas');
    canvas.width = W; canvas.height = H;
    const ctx = canvas.getContext('2d');
    ctx.setTransform(k, 0, 0, k, W / 2, H / 2);
    window.ZitchLoader.drawFrame(ctx, 0, { reveal: 1, shadow: false });
    const d = ctx.getImageData(0, 0, W, H).data;
    let x0 = W, y0 = H, x1 = -1, y1 = -1;
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      if (d[(y * W + x) * 4 + 3]) { if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y; }
    }
    if (x0 === 0 || y0 === 0 || x1 === W - 1 || y1 === H - 1) return { error: 'ribbon touches the render box' };
    const out = document.createElement('canvas');
    out.width = x1 - x0 + 1; out.height = y1 - y0 + 1;
    out.getContext('2d').drawImage(canvas, -x0, -y0);
    return { png: out.toDataURL('image/png'), w: out.width, h: out.height };
  }, SCALE);
  await browser.close();
  if (result.error) { console.error(result.error); process.exit(1); }
  fs.mkdirSync(path.dirname(OUT), { recursive: true });
  fs.writeFileSync(OUT, Buffer.from(result.png.split(',')[1], 'base64'));
  console.log(`Wrote ${path.relative(ROOT, OUT)} — ${result.w}×${result.h}`);
})();

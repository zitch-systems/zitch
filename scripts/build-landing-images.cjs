/* Makes the two pictures that need a browser:
 *   share-pin.png         what WhatsApp, X and others show when someone shares zitch.ng (1200 x 630)
 *   receipt-example.webp  the finished receipt for visitors without JavaScript
 * Serve the landing folder first (python3 -m http.server 8765 --directory landing), then:
 *   node scripts/build-landing-images.cjs http://127.0.0.1:8765
 */
const fs = require('fs'), path = require('path');
const { chromium } = require('playwright');
const base = process.argv[2] || 'http://127.0.0.1:8765', out = path.join(__dirname, '../landing/assets/landing-v3/');

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1200, height: 630 }, deviceScaleFactor: 1, reducedMotion: 'reduce' });
  await page.goto(base + '/index.html');
  await page.waitForSelector('canvas[data-ready="1"]');

  const receipt = await page.$eval('canvas[data-ready="1"]', c => {
    const small = document.createElement('canvas');
    small.width = 830; small.height = Math.round(c.height * 830 / c.width);
    const x = small.getContext('2d');
    x.imageSmoothingQuality = 'high';
    x.drawImage(c, 0, 0, small.width, small.height);
    return small.toDataURL('image/webp', 0.84);
  });
  fs.writeFileSync(out + 'receipt-example.webp', Buffer.from(receipt.split(',')[1], 'base64'));

  await page.addStyleTag({ content: `
    .top, .hero-act, .hero-scan, .hero-bank, .say, .ctl, .app, .fees, .safe, .faq, .end, .foot { display: none !important; }
    .talk { height: 630px; grid-template-columns: 72px minmax(0, 1fr) 40px 520px !important; }
    .hero { min-height: 0; justify-content: flex-start; padding: 64px 0; }
    .hero::before { content: "zitch"; order: -1; font-weight: 800; font-size: 46px; line-height: 56px; letter-spacing: -.045em; padding-left: 52px; margin-bottom: 118px; background: url(assets/landing-v2/ribbon-s.webp) 0 50% / auto 54px no-repeat; }
    .hero h1 { font-size: 100px; }
    .lede { font-size: 29px; margin-top: 30px; }
    .field-in { position: absolute; inset: 0; height: 630px; min-height: 0; max-height: none; justify-content: flex-start; }
    .field { position: relative; overflow: hidden; }
    .phone-chat { --pw: 388px; margin-top: 46px; }` });
  await page.evaluate(() => { document.querySelector('.lede').textContent = 'Transfers, airtime and bills on WhatsApp.'; document.querySelector('.wa-thread').scrollTop = 0; });
  await page.evaluate(() => document.fonts.ready);
  await page.screenshot({ path: out + 'share-pin.png' });
  await browser.close();
})();

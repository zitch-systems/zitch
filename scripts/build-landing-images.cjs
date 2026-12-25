/* Makes the two pictures that need a browser, in landing/assets/landing-v5/:
 *   share.jpg             what WhatsApp, X and others show when someone shares zitch.ng (1200 x 630)
 *   receipt-example.webp  the finished receipt for visitors without JavaScript
 * Serve the landing folder first (python3 -m http.server 8765 --directory landing), then:
 *   node scripts/build-landing-images.cjs http://127.0.0.1:8765
 * Published names are kept for a year, so give a changed picture a new name (here and in the pages).
 */
const fs = require('fs'), path = require('path');
const { chromium } = require('playwright');
const base = process.argv[2] || 'http://127.0.0.1:8765', out = path.join(__dirname, '../landing/assets/landing-v5/');

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1200, height: 630 }, deviceScaleFactor: 1, reducedMotion: 'reduce' });
  await page.goto(base + '/index.html');
  await page.waitForSelector('#chat canvas[data-ready="1"]');

  const receipt = await page.$eval('#chat canvas[data-ready="1"]', c => {
    const small = document.createElement('canvas');
    small.width = 830; small.height = Math.round(c.height * 830 / c.width);
    const x = small.getContext('2d');
    x.imageSmoothingQuality = 'high';
    x.drawImage(c, 0, 0, small.width, small.height);
    return small.toDataURL('image/webp', 0.84);
  });
  fs.writeFileSync(out + 'receipt-example.webp', Buffer.from(receipt.split(',')[1], 'base64'));

  await page.addStyleTag({ content: `
    body > :not(main), main > :not(.talk), .hero-act, .hero-bank, .ctl { display: none !important; }
    .talk { --hero: 630px; grid-template-rows: 630px; padding: 0 56px 0 64px; }
    .talk-pic img { object-position: 50% 62%; }
    .talk::before { inset: 0; background: linear-gradient(rgba(3, 30, 26, 0) 34%, rgba(3, 30, 26, .72) 62%, rgba(3, 30, 26, .94)); }
    .talk > .logo { position: absolute; left: 64px; top: 44px; gap: 13px; font-size: 48px; color: #04221f; }
    .talk > .logo .logo-mark { display: block; width: auto; height: auto; margin: 0; }
    .talk > .logo img { position: static; display: block; width: auto; height: 50px; margin: 0; }
    .talk > .logo::before { content: ""; position: absolute; z-index: -1; inset: -90px -160px -70px -90px; background: radial-gradient(closest-side, rgba(255, 255, 255, .8), rgba(255, 255, 255, 0)); }
    .hero { padding: 0 0 54px; }
    .hero h1 { font-size: 104px; }
    .hero .lede { max-width: none; margin-top: 26px; font-size: 32px; white-space: nowrap; }
    .field { --pw: 404px; width: 404px; align-self: start; padding-top: 44px; }` });
  await page.evaluate(() => {
    const logo = document.querySelector('.top .logo').cloneNode(true), mark = logo.querySelector('.logo-mark');
    mark.replaceChildren(Object.assign(new Image(), { src: 'assets/landing-v2/ribbon-s.webp' }));
    document.querySelector('.talk').append(logo);
    document.querySelector('.lede').textContent = 'Transfers, airtime and bills on WhatsApp.';
    // The chat as it is before the PIN: the payment waits to be approved.
    const ask = document.querySelector('#chat .bub-btn'), card = ask.closest('.msg');
    ask.removeAttribute('aria-disabled');
    while (card.nextElementSibling) card.nextElementSibling.remove();
  });
  await page.evaluate(() => Promise.all([document.fonts.ready, ...[...document.querySelectorAll('.talk img')].map(i => i.decode().catch(() => 0))]));
  await page.waitForTimeout(300);
  await page.evaluate(() => { document.querySelector('.wa-thread').scrollTop = 0; });
  await page.screenshot({ path: out + 'share.jpg', type: 'jpeg', quality: 86 });
  await browser.close();
})();

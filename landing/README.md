# zitch.ng

The public website: plain HTML, CSS and JavaScript. There is no build step. Cloudflare Pages publishes
this folder from `main`, and every branch gets its own preview address.

| File | What it is |
| --- | --- |
| `index.html` | The home page |
| `guides.html`, `whatsapp-banking.html`, and the payment guides | Public account and payment walkthroughs |
| `guides.css` | Shared guide layout and card styles |
| `terms.html`, `privacy.html`, `partnership.html` | Legal pages. The app, the emails and the WhatsApp sign-up form link to them |
| `pay.html` | Where a payment-request link opens (`/pay?account=…&phone=…`) |
| `404.html` | Any address that doesn't exist |
| `site.css`, `site.js` | What every page shares: styles, the menu, amounts of money |
| `home.css` | The home page's own styles: the top, the phone, the WhatsApp example, the photos |
| `account.js` | The made-up account that the WhatsApp example and the app example share |
| `chat.js` | The WhatsApp example |
| `app.js`, `app.css` | The app example |
| `stories.js`, `stories.css` | The video circles and the viewer they open |
| `_headers`, `_redirects` | Security headers, caching, and short links (`/a/…` and `/s/…` go to the API) |
| `prototype.html`, `app/`, `shared.jsx` | An older demo of the app at `/prototype`, hidden from search engines |

## Before you publish a change

```bash
python3 scripts/stamp-landing.py
python3 scripts/test-landing.py
```

The first command marks every CSS and JS file with its version, so a returning visitor
never gets an old copy. Run it after changing any of them. The second opens every page in Chrome at seven
widths and tries every animation, form and button. It needs `pip install playwright==1.55.0`. GitHub runs
it on each pull request that touches this folder.

To check the site that is really online, check out the commit it runs, then:

```bash
LANDING_URL=https://zitch.ng python3 scripts/test-landing.py
```

That also compares the headers it sends with `_headers`.

**Never change a file inside `assets/`, `uploads/` or `_ds/`.** Browsers keep them for a year. Add a file with a
new name, or a new folder, and point the page at that.

## The two phones

Both phones work. A visitor can type in the WhatsApp one and tap through the app one, and a payment in either changes
the balance in both, because they share `account.js`. The people, accounts and balances are made up, and nothing typed
there leaves the page.

`chat.js` repeats what the real bot says. Its wording was recorded from `backend/whatsapp`, and it follows the same
fees and Tier 1 limits. When the bot's wording changes, change it here too. The few lines that only make sense on this
page start with "On this page" or "This page". The look is WhatsApp's on an Android phone, measured on real screenshots:
sizes are in dp, 360 to the width of the phone (`calc(12 * var(--dp))` is 12 dp). The `look` checks hold them in place.

`app.js` repeats the screens of the real app (`app/`, `components/design/`). When those change, change it here too.

The data plans are the bank's own list on 23 December 2026, and the TV packages are the ones in
`backend/utility/management/commands/seed_plans.py`. The page says which month the prices are from. To bring the data
plans up to date, run this in the API's Render shell, paste what it prints into `PLANS` in `chat.js`, and change the month
in `index.html`:

```bash
python manage.py landing_data_plans
```

The receipts are the bot's own pictures, with the changing parts drawn over them by `chat.js`.

| Script | Makes |
| --- | --- |
| `scripts/build-landing-images.cjs` | `share-2.jpg` (what WhatsApp and X show for a link to the site) and the receipt shown without JavaScript |
| `scripts/build-landing-receipts.py` | The blank receipts that `chat.js` fills in |

## The photos and the videos

The photos are free ones from Pexels. [Its licence](https://www.pexels.com/license/) allows a business to use and crop them
without a credit. It does not allow us to suggest that the people or brands in them recommend Zitch, so never give them a
quote, a name or a "customer" label. A company's sign on the tower by the lagoon is painted out for the same reason.

| In `assets/` | Where | From |
| --- | --- | --- |
| `landing-v5/lagoon-*` | The top of the page | https://www.pexels.com/photo/37405043/ |
| `landing-v4/shop-*` | "Or send a picture" | https://www.pexels.com/photo/30020992/ |
| `landing-v4/sofa-*` | "Or send a picture" | https://www.pexels.com/photo/17792262/ |
| `landing-v5/end-*` | The end of the page | https://www.pexels.com/photo/38632982/ |

The top photo is fetched first, and small phones get a smaller one. Browsers fetch the others a little before a visitor
reaches them.

The videos in `landing-v5/video/` are small copies of the ads (720 pixels wide, 1 to 3 MB). Each has a first picture, a
round picture for its circle, and subtitles. A video has to start on its first picture, not on a fade from black, or it
flashes when it opens. Nothing of a video is fetched before a visitor opens it.

The type in the WhatsApp phone is Roboto (SIL Open Font License), and the emoji are Microsoft's Fluent set (MIT).

## Facts the page has to get right

- **WhatsApp:** every "Start a chat" button opens the bot, `https://wa.me/2349062831750?text=Hi` (`BANK_WHATSAPP` in
  `components/configFiles/links.ts`). People answer on +234 816 693 8327 (`SUPPORT_WHATSAPP`).
- **Fees:** the page itself says nothing about them. The payments in the two phones show the bank's charge, as the bot and
  the app do, and `Zitch.fee` in `site.js` is checked against `backend/wallet/transfer_fees.py`. The ₦100 on electricity and
  TV is the bank's charge on each bill. The bot and the app read it from the bank's list (`charge` in the deploy log), so if
  the bank changes it, change `billFee` in `account.js`.
- **Claims:** `backend/portal/test_landing_claims.py` stops user counts, ratings and services that aren't live from
  coming back. Add a store badge only once there is a verified link to the listing.
- **Legal:** Zitch Technologies Ltd (RC 6920451), Ogudu, Lagos. Have legal counsel
  confirm the wording of the Terms and the Privacy Policy, and compliance and Wema Bank confirm the wording and the
  use of the logos on the partnership page.
- **`.well-known/security.txt`** has an end date. The checks print a note two months before it.

## Security headers

`_headers` lets the pages load only this site's own files, plus Cloudflare's visitor statistics. So a page can't
have inline scripts, `style="…"` attributes or anything from another website. `prototype.html` has its own
looser rule with the fingerprint of its one inline script; the checks print the new one if that script changes.
Cloudflare Pages lets any other site's scripts read every file by default. `_headers` takes that permission away.

Cloudflare's Bot Fight Mode adds a small inline script to pages, which this rule blocks. The browser console shows
a message about it. Nothing on the page depends on it. Lighthouse takes a few points off for that message, and for the
lines Cloudflare's AI crawler setting puts in front of `robots.txt`. Both can be turned off in Cloudflare.

## The loader

`assets/zitch-loader.v1.js` is the turning coil, `ZitchLoader.mount(el, { height })`. The demo, the staff console and the
mobile app's loading picture (`scripts/bake-loader-sprite.cjs`) all come from it. The app phone on the front page
uses `assets/landing-v1/zitch-coil.v3.js`.

## The logo

`assets/brand/zitch-whatsapp-light-2.svg` is for light backgrounds, `zitch-whatsapp-dark-2.svg` for dark ones. Their letters are
shapes, so they need no font. The emails use the PNG copies, `zitch-whatsapp-dark.png` and, on the receipts' teal,
`zitch-whatsapp-teal.png`; so does the app phone's receipt. `site.js` draws over them, with the same lengths, to turn the coil and send the message.
Browsers keep the files for a year: give a changed logo a new file name.

## Hosting

Cloudflare → **Workers & Pages** → the `zitch` project: production branch `main`, no build command, output folder
`landing`. Another static host also works, but it won't read `_headers` and `_redirects`: copy those rules over, or the
approval links in WhatsApp stop opening.

The page that sold airtime and bills before WhatsApp banking is in git: `git show d07a767:landing/index.html`. An older one is in
`../landing-legacy/`.

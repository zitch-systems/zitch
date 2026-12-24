# zitch.ng

The public website: plain HTML, CSS and JavaScript. There is no build step. Cloudflare Pages publishes
this folder from `main`, and every branch gets its own preview address.

| File | What it is |
| --- | --- |
| `index.html` | The home page |
| `terms.html`, `privacy.html`, `partnership.html` | Legal pages. The app, the emails and the WhatsApp sign-up form link to them |
| `pay.html` | Where a payment-request link opens (`/pay?account=…&phone=…`) |
| `404.html` | Any address that doesn't exist |
| `site.css`, `site.js`, `chat.js` | Styles, page behaviour, and the WhatsApp example |
| `_headers`, `_redirects` | Security headers, caching, and short links (`/a/…` and `/s/…` go to the API) |
| `prototype.html`, `app/`, `shared.jsx` | An older demo of the app at `/prototype`, hidden from search engines |

## Before you publish a change

```bash
python3 scripts/stamp-landing.py
python3 scripts/test-landing.py
```

The first command marks `site.css`, `site.js` and `chat.js` with their version, so a returning visitor
never gets an old copy. Run it after changing any of the three. The second opens every page in Chrome at seven
widths and tries every animation, form and button. It needs `pip install playwright==1.55.0`. GitHub runs
it on each pull request that touches this folder.

To check the site that is really online, check out the commit it runs, then:

```bash
LANDING_URL=https://zitch.ng python3 scripts/test-landing.py
```

That also compares the headers it sends with `_headers`.

**Never change a file inside `assets/`, `uploads/` or `_ds/`.** Browsers keep them for a year. Add a file with a
new name, or a new folder, and point the page at that.

## The WhatsApp example and the app screens

`chat.js` repeats what the real bot says. Its wording was recorded from `backend/whatsapp`, and it follows the same
fees and Tier 1 limits. When the bot's wording changes, change it here too. The people, accounts and
balances are made up, and nothing typed there leaves the page.

The data plans are the bank's own list on 22 December 2026, and the TV packages are the ones in
`backend/utility/management/commands/seed_plans.py`. The page says which month the prices are from. To bring the data
plans up to date, run this in the API's Render shell, paste what it prints into `PLANS` in `chat.js`, and change the month
in `index.html`:

```bash
python manage.py landing_data_plans
```

The app screens in `assets/landing-v3/app/` are pictures of the real app with a made-up account. The receipts are the
bot's own pictures, with the changing parts drawn over them by `chat.js`.

| Script | Makes |
| --- | --- |
| `scripts/build-landing-images.cjs` | `share-pin.png` (what WhatsApp and X show for a link to the site), the QR code and the ribbon |
| `scripts/build-landing-receipts.py` | The blank receipts that `chat.js` fills in |

## The photos

The photo behind the phone goes with the message: `PLACES` in `chat.js` says which words bring which one. Only the
first is fetched with the page. Each photo is cut twice, tall for computers and wide for phones, with the face where the
phone won't cover it.

They are free photos from Pexels. [Its licence](https://www.pexels.com/license/) allows a business to use and crop them
without a credit. It does not allow us to suggest that the people or brands in them recommend Zitch, so never give them a
quote, a name or a "customer" label. A company's sign on the tower in the last photo is painted out for the same reason.

| In `assets/landing-v4/` | Where | From |
| --- | --- | --- |
| `market-*` | Behind the phone: sending money | https://www.pexels.com/photo/30464891/ |
| `street-*` | Behind the phone: airtime | https://www.pexels.com/photo/29838676/ |
| `friends-*` | Behind the phone: data | https://www.pexels.com/photo/26863813/ |
| `home-*` | Behind the phone: bills | https://www.pexels.com/photo/2397351/ |
| `wall-*` | Behind the phone: balance | https://www.pexels.com/photo/15231577/ |
| `camera-*` | Behind the phone: history | https://www.pexels.com/photo/30517381/ |
| `tailor-*` | Behind the phone: adding money | https://www.pexels.com/photo/34424048/ |
| `shop-*` | "Or send a picture" | https://www.pexels.com/photo/30020992/ |
| `sofa-*` | "Or send a picture" | https://www.pexels.com/photo/17792262/ |
| `lagoon-wide-*` | The end of the page | https://www.pexels.com/photo/37405043/ |
| `lagoon-tall-*` | The end of the page, on phones | https://www.pexels.com/photo/39393241/ |

## Facts the page has to get right

- **WhatsApp:** every "Start a chat" button opens the bot, `https://wa.me/2349062831750?text=Hi` (`BANK_WHATSAPP` in
  `components/configFiles/links.ts`). People answer on +234 816 693 8327 (`SUPPORT_WHATSAPP`).
- **Fees:** the table and the calculator are checked against `backend/wallet/transfer_fees.py`. The ₦100 on electricity and
  TV is the bank's charge on each bill. The bot and the app read it from the bank's list (`charge` in the deploy log), so if
  the bank changes it, change `BILL_FEE` in `chat.js`, the wording in `index.html` and `llms.txt`, and the app's pictures.
- **Claims:** `backend/portal/test_landing_claims.py` stops user counts, ratings and services that aren't live from
  coming back. Add a store badge only once there is a verified link to the listing.
- **Legal:** Zitch Technologies Ltd (RC 6920451), 10 Alh Jamiu Balogun, Ketu-Ikosi, Lagos. Have legal counsel
  confirm the wording of the Terms and the Privacy Policy.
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
mobile app's loading picture (`scripts/bake-loader-sprite.cjs`) all come from it.

## Hosting

Cloudflare → **Workers & Pages** → the `zitch` project: production branch `main`, no build command, output folder
`landing`. Another static host also works, but it won't read `_headers` and `_redirects`: copy those rules over, or the
approval links in WhatsApp stop opening.

The page that sold airtime and bills before WhatsApp banking is in git: `git show d07a767:landing/index.html`. An older one is in
`../landing-legacy/`.

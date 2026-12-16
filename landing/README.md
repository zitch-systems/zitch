# Zitch landing page — static deploy

Self-contained static site for Zitch: **WhatsApp banking first** (send money, airtime and data,
bills — by chat), with the Zitch app as the second half of the page. No build step, no server
code — deployable to any static host.

Pages: `index.html` (landing) · `terms.html` · `privacy.html` · `pay.html`. Type loads from local fonts; everything else `index.html` needs is in `assets/` (`brand/`, `logos/`,
`landing-v1/`).

What is on the landing page:

- **Product demos** — interactive WhatsApp example and an app preview inside responsive device frames. On narrow displays, switch between previews. The app loads when its frame first enters view. The gallery below shows all three screens on wide displays and offers Wallet, Home and Airtime controls on smaller displays.
- **Help** — the search box filters the existing FAQ questions and answers locally.
- **Chat demo** — a scripted copy of the real WhatsApp flow: "Hi" → numbered menu → reply with a
  number or type it → private form → name check → PIN → receipt. Every name, account and price
  in it is a sample; nothing is sent anywhere.
- **Logo tickers** — partner logos (`assets/partners-v1/`, the files supplied by the owner, only
  trimmed and resized) and provider logos run as two tickers. Without script, or with reduced
  motion, they are a still, centred row.
- **Small motion** — stats count up once, section headlines rise in word by word, the four
  "how it works" steps play in turn on wide screens, and a thin line under the nav tracks scroll.
- **Animated mark** — `landing-v1/zitch-coil.v2.js`, the same renderer as
  `assets/zitch-loader.v1.js` plus `decorative`, `maxDensity`, `fps` and adaptive segment size
  for small and background coils.

> `/assets/*` is cached as immutable for a year (`_headers`). Never edit a file under
> `assets/landing-v1/` in place: add `landing-v2/` (or a new filename) and point `index.html` at it.

> The previous VTU / bill-payment landing was replaced by this page. It is in git history:
> `git show d07a767:landing/index.html`. The older banking landing is still in `../landing-legacy/`.

> **WhatsApp:** every "Chat with Zitch / Chat on WhatsApp / Link your WhatsApp / Bank on WhatsApp"
> button opens the banking bot at `https://wa.me/2349062831750?text=Hi` (+234 906 283 1750, the
> Meta Cloud API number — same as `BANK_WHATSAPP` in `components/configFiles/links.ts`).
> Human support stays on +234 816 693 8327 (`SUPPORT_WHATSAPP`).

> The app links open a demo. Add store badges only when verified store URLs are available.

> **Legal details:** Terms and Privacy name the operator as Zitch Technologies Ltd (RC 6920451),
> 10 Alh Jamiu Balogun, Ketu-Ikosi, Lagos. Have legal counsel confirm the wording before relying on it.

`prototype.html` + `app/` + `shared.jsx` remain the interactive app prototype (served at
`/prototype.html`), independent of the marketing pages.

`assets/zitch-loader.v1.js` is the branded coil loader (`ZitchLoader.mount(el, { height })`) — the
prototype's boot splash and its "Authorizing payment…" state use it. It is also the source the
mobile app's loader sprite is baked from (`scripts/bake-loader-sprite.cjs`), so web and app play
the same animation. The filename is versioned because `/assets/*` is cached as immutable: bump it
(`v2`) when the animation changes.

Why split it out of the backend: the Django app on Render's free plan serves this page at `/`,
but free Render services sleep after idle — the first visitor waits ~50s for a cold start.
A static edge host serves it instantly and free.

Why split it out of the backend: the Django app on Render's free plan serves this page at `/`,
but free Render services sleep after idle — the first visitor waits ~50s for a cold start.
A static edge host serves it instantly and free.

## Deploy on Cloudflare (recommended)

Dashboard → **Workers & Pages → Create → Pages → Connect to Git** → pick `zitch-systems/zitch`:

- Production branch: `main`
- Build command: *(leave empty)*
- Build output directory: `landing`

Every push to `main` that touches this folder redeploys. Add the custom domain under
the project's **Custom domains** tab. The free plan allows commercial use and has
unmetered static bandwidth.

## Deploy on Vercel (alternative)

Add New → Project → import `zitch-systems/zitch`:

- Root Directory: `landing`
- Framework Preset: **Other** (no build command, output `.`)

Note: Vercel's free Hobby plan is licensed for **non-commercial use only** — for a
commercial product you need Pro ($20/seat/mo).

## Notes

- The "Sign in" / "Open the web app" links and the hero demo iframe point at `prototype.html`
  (the static app prototype, same one Render serves at `/prototype/`).
- The footer's "Admin portal" link was deliberately removed from this public copy — the staff
  console stays on Render at `/portal/`. Restore the `<li>` in `index.html` if you want it back.
- External CDNs used: Google Fonts (landing + prototype) and unpkg React/Babel (prototype only). The landing no longer loads Lucide.
- `_headers` sets security headers on Cloudflare Pages; other hosts (Vercel etc.) ignore the file.

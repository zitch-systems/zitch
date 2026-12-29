# Zitch API (Django) — build & run

Backend for the Zitch mobile app. Implements the exact endpoints the Expo app
calls. Runs in **MOCK mode** until you add aggregator/payment/SMS keys, so the
whole flow is testable with zero external accounts.

## Stack
- Django 5.1 (plain JSON views, no DRF)
- PostgreSQL in prod (SQLite locally)
- Token auth: opaque token via `Authorization: Bearer <token>` (or `access_token`
  in the body for older app builds — `require_user` accepts both)
- Render for hosting

## Run locally
```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # tweak if needed; SQLite works out of the box
python manage.py migrate
python manage.py seed_plans     # populate data/cable plans
python manage.py createsuperuser
python manage.py runserver      # http://127.0.0.1:8000  (admin at /admin/)
```

## Packages
Edit `requirements.in`, then write the exact versions and their checksums into
`requirements.txt`, which is what every build installs. With Python 3.11, as in
production:
```bash
pip install pip-tools
pip-compile --generate-hashes --strip-extras requirements.in   # add --upgrade to move everything
```
Dependabot does the same for its weekly update. `.github/workflows/dependency-audit.yml`
checks the result for known vulnerabilities every weekday.

## Point the app at it
In the mobile app, `components/configFiles/apiConfig.tsx`:
```ts
const baseUrl = "http://10.0.2.2:8000";   // Android emulator -> host machine
// device on same wifi: "http://<your-LAN-ip>:8000"
// production:          "https://api.zitch.ng"
```

## Smoke test (mock mode)
```bash
# register -> sends OTP (printed to server log in mock mode via send_sms)
curl -X POST localhost:8000/api/phone_verification/ -H 'Content-Type: application/json' -d '{"phone":"08012345678","email":"a@b.com"}'
# check the OTP in Django admin (OTP table) or server output, then:
curl -X POST localhost:8000/api/verify_otp/ -H 'Content-Type: application/json' -d '{"phone":"08012345678","otp":"<code>"}'
```

## Deploy to Render
1. Push this repo to GitHub (already done).
2. Render dashboard -> **New + -> Blueprint** -> select this repo.
   `render.yaml` creates the web service (rootDir `backend`) + Postgres.
   The API deploys in two steps, both run from `backend/`:
   - **Build Command** `./build.sh`: `pip install` and `collectstatic` only. It
     never touches the database, because Render builds while the previous
     release still serves and a later step can still fail.
   - **Pre-Deploy Command** `./predeploy.sh`: waits for PostgreSQL, runs the
     `audit_card_uniqueness` preflight, `migrate`, the env-gated one-shot hooks,
     `seed_plans` and the operator bootstrap (`seed_ops`). It runs after a
     successful build and before the new release takes traffic; a failure keeps
     the previous release serving. A service managed in the dashboard rather
     than by a Blueprint sync needs this set under Settings -> Build & Deploy ->
     Pre-Deploy Command. Until it is, `/readyz` reports not-ready for a release
     whose migrations are unapplied, so Render will not promote it.
   The WhatsApp worker and the scheduler cron never migrate: their builds run
   `wait_for_migrations` until the API's pre-deploy step has applied the
   release's migrations, and their start commands re-check with
   `migrate --check`.
3. After first deploy, set the service env vars (Wema/ALAT / Termii / Prembly keys).
4. Create an admin: Render shell -> `python manage.py createsuperuser`.
5. Set the app's `baseUrl` to the Render URL.

> Free tier sleeps after ~15 min and free Postgres expires — fine for testing,
> upgrade both to paid **before** handling real money (webhooks need always-on).

## Endpoints (all POST, JSON)
Auth: `/api/sigin/` · `/api/phone_verification/` · `/api/verify_otp/` ·
`/api/resend_verify_otp/` · `/api/set-password/` · `/api/set-transaction-pin/` · `/api/pin/reset/start/` ·
`/api/update_info/`
KYC: `/api/kyc/status/` · `/api/kyc/bvn/` · `/api/kyc/nin/` · `/api/kyc/face/`
Wallet: `/api/wallet_balance/` · `/api/user-transaction-history/`
Funding (Wema): `/api/wallet/account/create/` · `/api/wallet/wema/verify-otp/` · `/api/wallet/wema/resend-otp/`
Transfer (Zitch→Zitch): `/api/transfer/resolve/` · `/api/transfer/send/`
Utility: `/api/utility/{buyairtime,get_data_plans,get_data_plans_price,buydata,
get_cable_plans,get_cable_plans_price,validate_iuc,buycable,validate_meter,
buyelectricity}/`
Exams: `/api/exams/list/` · `/api/exams/buy/`
Loans: `/api/loans/status/` · `/api/loans/quote/` · `/api/loans/request/` · `/api/loans/repay/`
Fixed Save: `/api/savings/rates/` · `/api/savings/quote/` · `/api/savings/create/` · `/api/savings/list/`
Betting: `/api/betting/list/` · `/api/betting/fund/`
Zitch transfer: `/api/transfer/resolve/` · `/api/transfer/send/`
Bank transfer: `/api/transfers/banks/` · `/api/transfers/beneficiaries/` · `/api/transfers/resolve/` · `/api/transfers/send/`
Cards: `/api/cards/list/` · `/api/cards/create/` · `/api/cards/freeze/` · `/api/cards/details/` · `/api/cards/fund/`

## Fixed Save maturities
Matured plans are paid out (principal + interest credited to the wallet) two ways:
- **On access:** opening `/api/savings/list/` settles the caller's matured plans
  (`settle_user_maturities`), so payouts happen with no cron — even on Render's
  free tier.
- **Sweep:** `python manage.py run_maturities` pays out *every* due plan (for
  users who never open the app). The scheduler cron runs it daily at 01:05 UTC
  (`run_schedule`, see `utility/schedule.py`).

Payout is idempotent per plan, so overlapping runs never double-pay.

## Wallet funding flow (Wema / ALAT)
1. App calls `/api/wallet/account/create/` (or `/api/wallet/wema/create/`)
   `{access_token, bvn|nin}` -> Wema sends an OTP; the app confirms on
   `/api/wallet/wema/verify-otp/`, which persists the user's dedicated **NUBAN**
   and lifts their KYC tier.
2. To fund, the user makes a **bank transfer** to that NUBAN from any bank. Wema
   exposes **NO inbound-credit webhook**.
3. The `zitch-reconcile-wema` cron sweeps each Wema NUBAN's transaction history and
   credits every inbound (`creditType == "Credit"`) deposit — idempotent on Wema's
   `referenceId` (stored under a `WEMA-CR-` ledger key), so re-polling never
   double-credits. (`/api/fund/initialize/` and `/api/fund/verify/` remain but
   return a "top up by bank transfer" message — there is no hosted checkout.)
4. In MOCK mode (no Wema keys) the flow simulates success so it's testable offline;
   in production a missing key fails closed.

There are no money-movement webhooks to configure. Instead, ensure the
`zitch-reconcile-wema` cron is running (see `render.yaml`) — it handles both inbound
funding credits AND outbound payout settlement.

### Provider layout

Wema / ALAT is the sole money-movement rail (funding via OTP-provisioned NUBANs,
payouts + name enquiry + balance) and the BVN/NIN/vNIN KYC backend (Full KYC). The
views/services call provider-agnostic wrappers (`utility.providers.funding_*` /
`payout_*` / `verify_*`) that delegate to the Wema client (`utility/wema.py`).
Prembly is retained only for the image/biometric checks the number lookups can't do
— selfie/liveness, address, and ID-document OCR. Virtual cards use Wema's Virtual
Naira Card once `WEMA_CARD_KEY` is set, else the generic `CARD_ISSUER`
(VERIFY-BEFORE-LIVE — confirm the card endpoint shapes in `utility/wema.py`). Wema
exposes **NO webhooks** —
deposits and payout settlement are polled by `reconcile_wema`. Verify auth +
connectivity by POSTing JSON to `/wema-diagnose` with a diagnostic bearer token.
Wema endpoint shapes are marked
VERIFY-BEFORE-LIVE in `utility/wema.py` (esp. the `securityInfo` scheme, the live
host, and the tx-status legend).

### VTpass bill payments

The app and WhatsApp share the VTpass integration for Nigerian airtime, mobile data,
electricity and DStv, GOtv and StarTimes packages. VTpass uses Zitch's merchant float.
In live mode Wema collects the approved amount into the configured Zitch settlement
account before VTpass receives the order. The reconciler looks up each leg using its
own reference. A definitive VTpass rejection triggers a Wema refund before the local
balance is restored. Preserve both providers' access during a rollback so existing
pending purchases can settle.

1. Set `VTPASS_MODE=sandbox` and the three sandbox API keys on an isolated test
   deployment with `WEMA_SIMULATION=true`. On hosted staging with Django debug
   off, also set `ALLOW_PRODUCTION_SIMULATION=true`. Use a staging-only database
   and sandbox customer wallets. Set `VAS_PROVIDER=vtpass` and run
   `python manage.py sync_vtpass_catalogue`. The importer keeps Wema and VTpass
   plans separate and never removes an existing set when its replacement is empty.
2. Exercise successful and declined purchases, delayed collection and bill outcomes,
   prepaid tokens, and duplicate requests from the app and WhatsApp. Verify that
   the Wema refund credit is matched by its narration token and never counted as
   customer funding a second time.
3. Before live cutover, confirm with Wema that the configured settlement account can
   receive same-bank collections and is the Credit Wallet refund source. Configure
   the exact settlement account name and Wema routing code, record the Wema approval
   reference, and verify authenticated callbacks for collection and refund. Set
   `VTPASS_MODE=live`, add the production credentials and fund the VTpass wallet.
   Keep `VAS_PROVIDER=wema` as the default. Verify the same credentials and
   collection configuration on the API, WhatsApp worker and reconciliation job.
   Run `python manage.py sync_vtpass_catalogue` with the live keys. Confirm product
   access and IP whitelisting with VTpass before switching a service.
4. In the operator portal, open **Bill providers** with settings permission.
   Switch airtime, data, electricity, TV and exam PINs independently. Each change
   applies to new orders for all customers and is audited. A switch to VTpass
   checks the merchant balance without sending a purchase. Switch back to Wema
   (Off for exam PINs) to stop new VTpass orders. Keep both rails configured until
   all outstanding payments and refunds have cleared. Betting and Remita retain
   their separate availability checks.

## WhatsApp channel (deterministic; AI layer comes later)
A WhatsApp banking channel where a **linked** user checks balance and sends money
from chat. Built deterministic-first so money never depends on the AI being up.

- **Webhook:** `GET/POST /webhooks/whatsapp` — GET verifies against
  `WHATSAPP_VERIFY_TOKEN`; POST takes inbound messages (HMAC-verified via
  `WHATSAPP_APP_SECRET`, deduped on Meta's message id, acked 200, processed
  inline). Blank `WHATSAPP_TOKEN` ⇒ MOCK mode (outbound logged, inbound unsigned
  accepted) so the flow is testable with no Meta app.
- **Linking:** app calls `POST /api/whatsapp/link/start/` → a one-time code; the
  user sends `LINK <code>` from WhatsApp and the number binds to their account
  (`link/status/`, `link/unlink/` manage it). Unknown numbers get only the link flow.
- **Router (`whatsapp/router.py`):** keyword + numbered-menu + slot-filling that
  drives the SAME money services the app uses:
  - **Balance** and **NGN bank transfer** (name-enquiry → confirm → PIN →
    idempotent payout via `transfers.services.execute_payout`, shared with
    `/api/transfers/send/`).
  - **Airtime / data** (network → plan → phone → confirm → PIN) and **bills —
    electricity / cable** (meter/smartcard **validation** → confirm with the
    validated customer name → PIN), all via the shared `run_provider_purchase`
    (partner bank). Prepaid electricity returns the token in the receipt.
  - PINs are masked in the message log; every flow cancels after one wrong PIN.
- **AI intent layer (`whatsapp/ai.py`):** when `LLM_API_KEY` is set and the AI
  is enabled (global `SystemSetting.ai_enabled_global` AND per-user
  `WhatsAppLink.ai_enabled`), free-form text is mapped by an LLM (Claude, tool
  calling, temperature 0) to ONE structured intent, which is dispatched to the
  same deterministic flows above. The model only proposes — validation, confirm,
  and PIN still gate every movement. Explicit keywords/menu/paste always run
  deterministically first, and with the AI off (no key, or either toggle) the
  channel is fully menu-driven. The parsed intent is stored on the inbound log.
- **Multi-currency + FX (`wallet/forex.py`, Fincra):** NGN lives in `Wallet`;
  USD/GBP/CAD in `CurrencyWallet`. `balance` shows every funded currency;
  `convert` quotes a rate (margin from `SystemSetting.fx_margin_bps`), shows a
  time-boxed confirm, and on PIN-within-TTL settles atomically (debit source,
  credit target, ledger pair tagged with `currency`). The quote is single-use
  and expiry-checked, so a stale rate is never settled. Corridor-aware: CNY is
  quote/display-only (blocked from settlement, §13). Blank `FINCRA_SECRET_KEY`
  => MOCK rates so it's testable offline.
- **Operator backend (Django admin + staff endpoints):**
  - **Conversation monitor + handover (§10):** `ConversationState` per number;
    `POST /api/whatsapp/ops/handover/` pauses the bot (and the conversation's AI
    scope), `ops/return-to-bot/` re-enables it, `ops/reply/` sends an agent
    message. While a conversation is `human`, the bot stays silent. The message
    log (with the parsed AI intent) is the inbox, browsable in Django admin.
  - **Broadcasts (§9):** `Broadcast` + `BroadcastRecipient`; `ops/broadcast/`
    creates a maker/checker request, and only a different broadcast operator can
    approve the durable outbox. **Marketing only reaches opted-in users**; utility
    reaches all linked. `STOP`/`UNSUBSCRIBE` flips `marketing_opt_in` off. Delivery
    callbacks update per-recipient status + roll-up counts. Definite blocks are
    recorded; provider-ambiguous calls become `unknown` and are never blindly retried.
  - **Audit (§hard-rule #10):** `AuditLog` records handovers, agent replies, and
    broadcasts (actor + before/after).
  - **RBAC (§11):** every `/api/ops/*` endpoint is staff-gated and role-checked
    server-side (`portal/roles.py`): superuser ⇒ `super_admin`; otherwise the
    `super_admin` / `finance` / `support` Django **group** sets the role, and a
    staff user in none of them is `read_only`. Caps are returned at login and
    mirrored in the portal UI, but the server check is the gate.

## Web surfaces (operator portal)
- **The public site is not served here.** It is zitch.ng (`landing/`, on Cloudflare
  Pages). `/`, `/prototype/`, `/console/` and `/console/app/` used to show old copies
  of it and redirect there now. The health probe is `/healthz` (render.yaml points there).
- **Every response has a content policy** (`common/middleware.py`): nothing is allowed
  unless the view sets its own `Content-Security-Policy`. A new page with a script or a
  style needs a nonce, like `whatsapp/scan_views.py`.
- **Operator portal** at `/portal/`: the admin design wired to live data via 25
  staff endpoints under `/api/ops/` (login, overview KPIs, users + freeze/PIN
  unlock, KYC queue + approve/reject, transactions + requery, FX margin +
  corridor pauses, products incl. card freeze + maturity sweep, WhatsApp inbox
  riding the ops handover/reply endpoints, broadcasts, AI kill switch, webhook/
  recon log, audit, settings + team). Every mutation is audit-logged with
  before/after. Sign in with a **staff** account (`createsuperuser`, or staff +
  one of the role groups).
- Corridor pauses are enforced in `wallet/forex.py` (`fx_corridor_<ccy>_enabled`,
  default on; CNY stays settlement-blocked in code regardless).

Set the webhook URL + `WHATSAPP_VERIFY_TOKEN` in the Meta app dashboard and fill
the `WHATSAPP_*` env vars (see `.env.example`). Start the durable worker only after
following `../docs/whatsapp-production-operations.md`.

## Before go-live (TODO)
- **HTTPS hardening is automatic.** With `DJANGO_DEBUG=false` (set in
  `render.yaml`), Django enforces the HTTPS redirect, secure session/CSRF
  cookies, and 1-year HSTS behind Render's TLS proxy, so `manage.py check
  --deploy` is clean. HSTS **preload** stays opt-in (`DJANGO_HSTS_PRELOAD=true`)
  because it's hard to reverse, and a deploy still running on the dev
  `SECRET_KEY` now fails fast instead of booting insecure.
- **Apply the production Blueprint deliberately.** `render.yaml` declares a paid
  always-on web service, WhatsApp worker, shared cache and paid Postgres. Review cost
  and confirm it adopts the existing Render resources rather than creating duplicates;
  then remove the live database's current public `0.0.0.0/0` allow-list entry.
- **VAS is partner-bank only.** There is one VAS rail — Wema/ALAT, via the
  `utility/providers.py` `vtu_*` wrappers (the name is historical). There is no
  fallback provider, so an unmapped service is NOT quietly fulfilled elsewhere: it is
  refused before any debit. **Airtime** works as soon as `WEMA_AIRTIME_KEY` is set.
  **Data/cable** need `python manage.py seed_wema_plans` (run with live keys; review
  with `--dry-run` first): it lists the bank's own data packages as our plans and maps
  each bouquet's `wema_code`. **Electricity/betting** need `--only billers` to map a
  `WemaBiller` row each. Until a service is mapped it is off sale.
- **`WEMA_VAS_STATUS_LEGEND` / `WEMA_BILLS_STATUS_LEGEND` gate VAS sales.** ALAT's
  status endpoints answer with a bare integer `transactionStatus`; the confirmed
  payment legend is 200 success, 400 failure and 401 authentication/API failure.
  Without a configured map a purchase that comes back `PROCESSING` could never be
  settled OR refunded — the customer would be debited for nothing, permanently.
  `providers.vas_can_settle()` therefore refuses such a purchase up front (the debit
  is refunded by the normal failure path) and pages. Set the confirmed values as
  `<int>=success|pending|failed` pairs, and VAS turns on with no deploy.
- Wema / ALAT request/response shapes are VERIFY-BEFORE-LIVE: set `WEMA_CHANNEL_ID`,
  `WEMA_WALLET_KEY` (+ `WEMA_CARD_KEY` / `WEMA_AIRTIME_KEY` / `WEMA_BILLS_KEY` /
  `WEMA_KYC_KEY`), `WEMA_SOURCE_ACCOUNT`, the live `WEMA_BASE_URL`, and a random
  32+ character `WEMA_SECURITY_INFO` value for Wema to echo on callbacks. Confirm
  the account-creation (OTP), disburse, name-enquiry and identity
  (BVN·NIN·vNIN) field names and the tx-status legend against Wema's integration guide. Verify auth
  + connectivity by POSTing JSON to `/wema-diagnose` with a diagnostic bearer token.
- Set `TERMII_API_KEY` (the key alone doesn't make OTPs arrive — `TERMII_SENDER_ID`
  must be approved AND DND-whitelisted), `PREMBLY_API_KEY` / `PREMBLY_APP_ID`
  (selfie/liveness + address + ID-document only), and (when a card issuer is chosen)
  `CARD_ISSUER_*` / `CARD_PROVIDER` — confirm the request/response mapping in
  `utility/providers.py` / `utility/wema.py`.
- Auth accepts `Authorization: Bearer <token>` (preferred) or body `access_token`.
  The app's `lib/api.ts` `apiPost`/`apiJson` helpers send the Bearer header and
  the core money screens use them; remaining screens can adopt incrementally —
  the body token still works, so nothing breaks mid-migration.
- Replace seeded plans with the live aggregator catalogue.
- Bank transfers use Wema payouts (`ProcessClientTransfer`), debited from the sender's
  own NUBAN (falling back to the `WEMA_SOURCE_ACCOUNT` pool). Wema has **no payout
  webhook**: a payout that comes back `PENDING`/`PROCESSING` stays PENDING until the
  `zitch-reconcile-wema` cron polls `ConfirmClientTransferStatus` and settles
  (`SUCCESS`) or reverses (`FAILED`) it. Ensure that cron is enabled on a paid plan.

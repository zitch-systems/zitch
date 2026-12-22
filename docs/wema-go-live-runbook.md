# Wema / ALAT go-live runbook

> **Current route: Wema Partnership only, as of 13 October 2026.** Start with
> [Partnership deployment and historical funds](wema-partnership-return.md) and
> [current release gates](partnership-audit-2026-10-13.md). The separate virtual-account
> integration, enrollment and callbacks are removed. Historical financial records
> and liability holds remain protected; obtain bank evidence to resolve them.
> “VAS” elsewhere in this runbook means the bank's airtime/data/bill products,
> not the removed account integration.

The ordered checks for taking Zitch from **sandbox/mock** to **live money**
on the Wema/ALAT rail. A passing preflight checks configuration; it does not
certify provider delivery, financial reconciliation, or settlement of historical funds.

> **Historical 17 September 2026 audit:** that audit found production routing to
> Oregon and an earlier Frankfurt ledger. It is retained as migration evidence,
> not as current routing status. Frankfurt is the active target now; use the
> [current Frankfurt billing restoration order](frankfurt-billing-restoration-2026-10-03.md)
> for promotion and verification. Do not purge, overwrite, or adjust real
> customer data merely to make a health check pass.

> **One-line status check any time:** `python manage.py wema_preflight`
> (add `--strict` to also gate on the non-money rails). It exits non-zero until
> every hard gate passes. Public `/healthz` and `/readyz` only establish service
> health and dependency reachability; they do not certify banking readiness.
>
> **No shell? Start at `/admin/diagnostics/`.** It renders the preflight and every
> rail probe as a page, using your existing admin login — no token, no terminal. The
> deploys that most need a go-live gate are the ones without a shell (Render's free
> tier has none), and the `*-diagnose` endpoints all need an `Authorization` header,
> which in practice means curl. Every step below names its admin or HTTP equivalent.
> (For scripting, the endpoint form is `GET /preflight` with a diagnostic bearer
> token: same command, same wording, `200` ready / `503` not, `?strict=1` for
> `--strict`.)

The preflight also requires recent financial-control evidence for an installation
with wallets: internal integrity and settlement results no older than 26 hours,
and external balance reconciliation no older than 7 hours. The latest result must
pass; an older successful run cannot mask a newer failure. Missing evidence,
unverified opening histories, unreadable balances and inconsistent settlement
snapshots block both `core` and `full` scope. A passing check is still not a
substitute for physical-device, SMS, provider and live-settlement acceptance.

---

## 0. What "go-live" actually gates on

Three things must be true before real money can move. Two are hard gates the
preflight enforces; the third is operational.

1. **Wema live keys present** — channel id + wallet key + per-product keys.
2. **Pointed at the live host** — `WEMA_BASE_URL` is the live ALAT host, not
   `apiplayground.alat.ng`.
3. **A funded / provisionable path** — either a working BVN/NIN provisioning path
   on the live host, or a funded `WEMA_SOURCE_ACCOUNT`, so the
   account → lift-PND → fund → transfer loop can actually be exercised.

Get these from Wema (see `docs/wema-migration.md` → "To go live"). Until then,
the preflight will correctly report **NOT READY** and no real money can move.

---

> September 17 audit: see [Frankfurt verification and release checklist](audit/2026-09-17-platform-review.md). Pilot host authorization, live runtime health, and application test success are separate checks.

## 1. Environment variables

Set these in the **Render dashboard** (they are `sync: false` in `render.yaml`, so
they live only in the dashboard, never in git). **Crons are separate processes
from the web service** — the `WEMA_*` and `SENTRY_DSN` values must be set on the
crons too (`render.yaml` already declares the slots on each).

### Money rail (the hard gates)

| Var | What it is | Where it comes from |
|---|---|---|
| `WEMA_CHANNEL_ID` | Channel identifier (travels in the `access`/`x-api-key` header) | Wema |
| `WEMA_WALLET_KEY` | **Wallet Services** subscription: wallet creation, credit/debit wallet, account management, notifications and bills. | Wema |
| `WEMA_CARD_KEY` | **Virtual Naira Card** subscription; no wallet-key fallback. | Wema |
| `WEMA_CARD_PRODUCT_KEY` | Card product id (`cardKey`) required to issue a virtual card; distinct from the subscription key. | Wema |
| `WEMA_AIRTIME_KEY` | Optional airtime/data override. This tenant uses the approved `WEMA_WALLET_KEY` fallback for airtime/data; do not require a separate VAS key. | Wema |
| `WEMA_BILLS_KEY` | Optional override; Wallet Services already covers Bills Payment. | Wema |
| `WEMA_UPGRADE_KEY` | **Account Upgrade API** subscription used for bank-side tier/status sync. | Wema |
| `WEMA_REMITA_KEY` | **Remita Payment** subscription; no wallet-key fallback. | Wema |
| `WEMA_BNPL_KEY` + merchant credentials | **Buy Now Pay Later** subscription; debt-creating steps stay product/compliance gated. | Wema |
| `WEMA_KYC_KEY` | Reserved for the separate Partnership Account KYC API; current identity flow uses wallet provisioning. | Wema |
| `WEMA_SOURCE_ACCOUNT` | Pool NUBAN that funds pool-sourced payouts | Wema |
| `WEMA_SECURITY_INFO` | Strong random seed **we** choose. Zitch sends a unique HMAC derived from this seed and each transaction reference; the seed itself never crosses the wire. Minimum 32 characters. | us |
| `WEMA_BASE_URL` | Live ALAT host (differs from `apiplayground.alat.ng`) | Wema |
| `WEMA_SIMULATION` | **Deploy-wide simulation switch.** `true` puts the WHOLE stack (Wema payments, airtime/data/bills, cards, FX, Mono, KYC) into mock mode so every feature can be walked end-to-end with no real money. **Must be unset/blank for live** — `wema_preflight` hard-fails while it is on. | — |

### Supporting

| Var | Why |
|---|---|
| `SENTRY_DSN` | So the reconcile crons can page on drift/outage (they call `utility.alerts.alert`). Set it on the **web service and every cron**. |
| `WEMA_DIAG_TOKEN` | Enables the `/wema-diagnose` remote self-test using an `Authorization: Bearer …` header. |
| `DIAG_TOKEN` | Enables `/preflight`, `/sms-diagnose`, and `/wema-callbacks-diagnose` using bearer auth (either diagnostic token opens the callback probe). Never put either token in a URL. |
| `COMPLIANCE_EXPORT_EMAIL` | Where an NDPR data-subject export is delivered (Django admin → Users). Unset means that action **refuses** — the export is never shown in a browser, so with no destination there is nowhere safe for it to go. Set it before you need it: the NDPR clock is 30 days and it is not a good day to discover the setting. |
| `RESEND_API_KEY` | Transactional email (`RESEND_FROM_EMAIL` is already `no-reply@send.zitch.ng`). |
| `TERMII_API_KEY` | The SMS / OTP-by-SMS rail — the only one. **Blank = mock mode: nothing is sent**, so no user receives a code. |
| `TERMII_SENDER_ID` | Sender ID (default `Zitch`) — **must be approved AND whitelisted for DND**, or messages are accepted by the API and never reach the handset. |
| `TERMII_BASE_URL` | Termii's regional host for *your* account (see the Termii dashboard). |

> ⚠️ **Test-only switches — pre-launch testing ONLY, all must be UNSET for go-live.**
> `wema_preflight` **hard-fails** while any of these is set, so readiness cannot pass
> until you remove them.
>
> | Var | What it enables (test only) |
> |---|---|
> | `TEST_OTP_PHONE` / `TEST_OTP_CODE` | That one number accepts a fixed OTP code, so you can sign in before the SMS sender ID is approved. |
> | `ALLOW_PRODUCTION_TEST_OTP` | Required alongside the two above whenever `DEBUG` is off — without it the app **refuses to boot** (`production_checks.py`), because a fixed code on a live host is an account takeover if the pair leaks. Setting it does **not** make the deploy launch-ready: `wema_preflight` still hard-fails on `TEST_OTP`. |
> | `SIMULATE_DEPOSIT_TOKEN` | With `WEMA_SIMULATION=true`, gates two dev endpoints (both **404 whenever `WEMA_SIMULATION` is off**, so neither can touch a live deploy): `POST /api/dev/simulate-deposit/ {token, phone, amount}` credits mock money (the "money-in" step), and `POST /api/dev/simulate-kyc/ {token, phone, tier?}` marks a user KYC-verified to `tier` (1–3, default 3) and provisions a mock NUBAN — so tiers / virtual-account / limit-gated features work without real identity data. |
>
> Removing the variables does not remove the DATA they created — see **Step 2b**,
> which purges the balances, mock NUBANs and fake KYC tiers left behind.
>
> **End-to-end simulation walk:** with `WEMA_SIMULATION=true` the whole stack is mocked,
> so **every** feature works — transfers, airtime/data/bills, virtual cards, FX, loans,
> savings, statements. Set the test vars, sign up with `TEST_OTP_PHONE`, then `curl`
> **simulate-kyc** (get verified + an account number) and **simulate-deposit** (load a
> balance), and walk the app. Delete all of them before launch (`wema_preflight`
> enforces this).

No `*_PROVIDER` flip is needed — `wema` is already the default funding, payout and
KYC rail.

---

## 2. The ordered procedure

### Step 0 — infrastructure
- Upgrade the **web service** off `free` (no sleep) and the **Postgres** off `free`
  (the free tier expires). The crons already require `starter`.

### Step 1 — set least-privilege keys, still on sandbox
- Rotate every key ever shown in screenshots or Slack. Enter replacements directly in
  Render; never paste them into tickets, chat, logs or source.
- Set `WEMA_CHANNEL_ID`, `WEMA_WALLET_KEY`, `WEMA_SOURCE_ACCOUNT` and the keys for
  features actually enabled. Leave unused product keys out. Keep `WEMA_BASE_URL` on
  `apiplayground.alat.ng` for now.
- Web and worker need feature keys. Reconcile crons need only the keys declared in their
  Blueprint blocks. Set `SENTRY_DSN` everywhere.

### Step 2 — confirm keys load (still sandbox)
- Run: `python manage.py wema_preflight` (no shell: `GET /preflight`)
  - Expect: `Wema live keys` → **PASS**, `Live host` → **FAIL** (still sandbox —
    correct at this step). `securityInfo` and the callback token are hard gates;
    configure strong development values before profiling or transaction testing.
- Or hit `/healthz` and confirm `funding_wema: true`, `wema_sandbox: true`.
  (`funding_wema_security_info` reports whether the required callback value is set.)

### Step 2b — purge the simulation data (BEFORE the live host)

Simulated deposits are written through the same path a real reconciled deposit
takes, so they are ordinary ledger credits: `integrity_check` cannot see them
(balance and ledger agree — it is only the money behind them that never existed),
and the balance stays spendable once the rail is live. Bank payouts are already
refused for a wallet carrying a mock NUBAN. Still reconcile simulation data before
enabling live rails: ledger integrity alone does not establish real bank backing.
The retired VTU provider is not a supported escape path.

- Run: `python manage.py purge_simulation_data` — read-only, reports what it finds.
- Then: `python manage.py purge_simulation_data --confirm`

It keys on the only two durable markers simulation leaves: the `WEMA-CR-SIM-`
reference prefix and `(demo)` in `Wallet.bank_name`. For each account with no real
ledger activity it appends a compensating debit that withdraws the fake credit
(the ledger is append-only — migration `0017` installs a Postgres trigger that
refuses any DELETE), recomputes the balance from the ledger, clears the mock NUBAN
so a real one can be issued, withdraws the simulated KYC tier, and freezes the
account (`--keep-active` opts out). Re-running is safe.

An account holding **real** ledger rows is reported and left alone — that is the
case needing a human, typically fake naira already spent on a live rail. Settle
those by hand, then re-run.

Add `--fail-nonzero` to use it as a gate: it exits 1 while any simulation data
remains, so it belongs next to `wema_preflight` in whatever you use to decide the
deploy is ready.

### Step 3 — live host
- Set `WEMA_BASE_URL` to the **live** ALAT host on the web service and all crons.
- Redeploy so every process picks up the new env.

### Step 4 — preflight must now say GO
- Run: `python manage.py wema_preflight` (no shell: `GET /preflight`, expect `200`)
  - Expect: **`RESULT: GO`** (every hard gate PASS). If not, stop and fix.
- `/healthz` should now show `wema_sandbox: false`.

### Step 5 — live connectivity probes (no money moved)
- `POST /wema-diagnose` with `Authorization: Bearer <WEMA_DIAG_TOKEN>` and JSON
  `{"account":"<10-digit>","bank":"<code>"}` — proves auth plus a real
  name-enquiry against the live gateway. BVN/NIN/OTP test inputs also belong in JSON,
  never a URL.
- `python manage.py wema_banks_sync` — compares our payout `bank_code`s against the
  rail's own `GetAllBanks` list. Ours were seeded from a NIBSS/Paystack mirror, and
  the rail resolves recipients in ITS code space: a bank whose code differs fails
  name enquiry, and the gateway reports that as *"account enquiry failed, confirm
  that the account number is valid"* — it never says the bank code is wrong. Exits 1
  while anything differs; `--apply` takes the rail's codes (ambiguous name matches
  are reported for a human, never auto-applied). **No shell:** the read-only half is
  the `bank_codes` block of `POST /wema-diagnose`, and the fix is Django admin →
  Banks → *"Sync bank codes from the payout rail"*.
- VAS (airtime/data/bills) has no probe of its own — it runs on the partner bank, so
  `/wema-diagnose` and `/preflight` cover it. `/preflight` is the one to read: it
  reports whether each VAS product is keyed AND whether its confirmed status legend
  (`WEMA_VAS_STATUS_LEGEND` / `WEMA_BILLS_STATUS_LEGEND`) has an unambiguous terminal
  outcome. An all-pending legend is not ready. Without a usable legend a
  `PROCESSING` purchase could never be settled or refunded, so purchases of that
  product are **refused up front** (the customer is not charged) — see
  `docs/wema-migration.md`. Configure 200=success, 400=failed and
  401=unauthorized_authentication_failed_or_invalid_api for each enabled payment map.
  A refused
  status lookup is not a failed purchase; never refund from it. See
  [18 September incident note](wema-incident-2026-09-18.md) for the interim holds.
- `GET /wema-callbacks-diagnose` with a diagnostic bearer token — prints the
  four callback URL **templates** and confirms each
  resolves and that a wrong secret is refused. Read
  `ready_to_send_to_the_bank: true` before handing anything to the bank; the
  `blockers` list says what to fix otherwise. The response never contains the
  callback secret; substitute it from the deployment secret store when profiling.

  Cheapest possible check without any tooling: open a callback URL in a browser.
  The method check runs before the secret check, so a live route answers **405**
  (POST-only). A **404** means the route isn't deployed; a **502/503** means the
  service isn't up.

### Step 5b — profile the callbacks for PRODUCTION
- The dev/sandbox callbacks were profiled on 2026-07-28; production profiling was
  deliberately deferred to this point by agreement with Wema. Combine the four templates
  from `/wema-callbacks-diagnose` with the rotated secret in the deployment secret store,
  send the resulting URLs to the bank through the agreed secure channel, and wait for confirmation — the rails
  do not work until the bank has them.
- Before sending, rotate `WEMA_CALLBACK_TOKEN` to a value that has NOT been used for dev
  (keep the old one in `WEMA_CALLBACK_TOKEN_PREV` for the overlap). The dev token was shared
  in a Slack channel in Wema's workspace, so reusing it for production carries that exposure
  across. See `docs/wema-callback-profiling.md` §2.
- Once a production callback has arrived, read the observed source IP out of
  `whatsapp.WebhookEvent` and then set `WEMA_CALLBACK_ENFORCE_IPS=true`.

### Step 6 — seed the catalogue
- `python manage.py seed_wema_plans` — puts the bank's own data packages on sale
  (those whose size, validity and price are clear) and maps each bouquet onto its
  `wema_code` (cable scoped per biller). Re-runnable. **No shell:** Django admin →
  Data plans (and Cable plans) → *"Preview a Wema catalogue sync"*, then *"Apply"*.
  Preview first and read each line against the bank's package named on it: a wrong
  `packageCode` sells the customer something other than what they paid for.

### Step 7 — controlled smoke test (small real money)
1. Provision a NUBAN for a test user (BVN/NIN → OTP), confirm PND is lifted.
2. Open the app's Add money screen (or ask the chat for account details), then fund
   it with a **small** real transfer; the worker reads a watched account every 10 s,
   so it should be credited and alerted within seconds. The scheduler cron
   (`run_schedule`, every 5 min) is the backstop.
3. Send a **small** payout to a known account; confirm it settles via
   `confirm_transfer_status` on the next reconcile.
4. Buy the smallest airtime unit; confirm it delivers.

### Step 8 — confirm the safety nets are running
One cron, `zitch-reconcile-wema-ry6y`, runs `python manage.py run_schedule` every
5 minutes (`utility/schedule.py`). `python manage.py run_schedule --list` shows
each job's latest slot and how its run went.
- `reconcile_wema` (every run) — funding + payout and purchase settlement.
- `reconcile_balances` (00:05/06:05/12:05/18:05 UTC) — ledger vs the bank's NUBAN balance.
- `integrity_check` (02:35), `aml_scan` (05:05), `settlement_report` (06:15),
  `run_maturities` (01:05), `purge_expired_sessions` (03:45).
- Findings are emailed to `OPS_ALERT_EMAILS` and sent to Sentry (`SENTRY_DSN`),
  and the run stays green. With neither set, the checks fail the run as before.

### Step 9 — monitor
- Watch `/healthz`, Sentry, and the `recon.*` AuditLog rows for the first days.

---

## 3. `/healthz` booleans by stage

| Boolean | Sandbox (now) | After Step 4 (GO) |
|---|---|---|
| `funding_wema` | `false` | `true` |
| `funding_wema_security_info` | `false` | `true` |
| `wema_sandbox` | `true` | **`false`** |
| `funding_wema_simulation` | maybe `true` | `false` |
| `payout_live` / `kyc_wema` | `false` | `true` |

Real money can only move when `funding_wema_security_info: true` **and**
`wema_sandbox: false`. Either being wrong means live calls are rejected and
auto-refunded — a safe outage.

---

## 4. Rollback

Going live is reversible in one step:
- Set `WEMA_BASE_URL` back to `https://apiplayground.alat.ng` (or set
  `WEMA_SIMULATION=true`, or blank the keys) and redeploy.
- The rail immediately fails closed: live money calls stop; nothing is stranded
  (a debit with no gateway confirmation auto-refunds on the next reconcile).

---

## 5. What the scheduled jobs alert on

Every alert below is emailed to `OPS_ALERT_EMAILS` (once per 6 h while it lasts)
and sent to Sentry. A job that crashes is retried on the next run, and alerted
when its attempts run out.

| Job | Alerts when | Your move |
|---|---|---|
| `reconcile_wema` | the run crashes, or **every** gateway call in a run fails (systemic auth/outage) | Check `/wema-diagnose`; a transient blip clears next run. |
| `reconcile_balances` | **ledger > bank** (possible float leak / double-credit) or **bank > ledger** (a credit or fee the ledger lacks) | Investigate that user's ledger vs NUBAN. A bank surplus from the 13 Nov double-VAT fee is refunded with `refund_fee_overcharge`. |
| `integrity_check` | stored balance ≠ ledger for any wallet | A money bug or tampering — investigate before it compounds. |
| `settlement_report` | customer liability exceeds the assets held, or balances have no Wema account | See `docs/settlement-operating-model.md`. |
| `aml_scan` | an AML case passes its 30-day filing deadline | See `docs/compliance-operations.md`. |

See `docs/wema-migration.md` for the rail internals and the remaining
verify-before-live items.

# WhatsApp production operations

Current operating route: **Wema Partnership only**. See [the current release review](partnership-audit-2026-10-13.md) and [Partnership deployment and historical funds](wema-partnership-return.md). The separate virtual-account integration, enrollment, callbacks and customer screens are removed. Historical records and liability holds remain protected.

## Runtime and delivery

The API verifies Meta signatures and the configured phone-number ID, stores accepted messages in Postgres, and acknowledges after the insert commits. The dedicated WhatsApp worker processes the durable queue. Duplicate message IDs cannot execute a new command twice.

The API, worker and scheduled jobs run in Frankfurt. Verify the actual service IDs and deployed revisions in Render; repository configuration alone does not establish live state. Database external access remains closed. API and worker must share the appropriate database, cache, identity/OTP hashing and queue encryption configuration.

Sensitive queued content is encrypted; operational logs retain redacted text. Provider timeouts with an uncertain send outcome remain uncertain rather than being blindly resent. Review dead letters, queue backlog and outbound delivery errors through authenticated diagnostics.

Public `/healthz` and `/readyz` establish service health only. Use authenticated `/admin/diagnostics/`, the internal WhatsApp diagnostics and Meta delivery evidence to verify:

- signed incoming events reach the correct account and number;
- the dedicated worker is processing current jobs;
- outgoing messages are accepted and delivered;
- the configured published Flow matches the reviewed `backend/whatsapp/flow_assets/pin_flow.json`, including removal of retired setup screens and actions;
- payment and verification callbacks reach the correct live endpoints.

A backend deploy does not update a published Flow: publish and select the reviewed asset, then verify its live contents. A published Flow or a valid Meta token alone does not prove a complete customer journey. Meta can omit subscribed-field metadata; an omitted field list is unknown, not proof of an absent subscription.

A customer who uses a WhatsApp username, and whose number has exchanged no message with ours in the last 30 days, reaches us without a phone number. They are asked to share it with WhatsApp's own button, and the log says `wa_sender_without_number`. The shared number is sent one line and is never treated as proof of who is writing: the account is still found by the number WhatsApp names in the next message. See `backend/whatsapp/usernames.py`.

## Signup and identity

New customers can start signup from WhatsApp. Private signup/password, identity and transaction-PIN inputs use the secure Flow or the implemented secure browser journey. Do not ask customers to paste passwords, PINs, BVNs or NINs into the conversation.

The account begins unverified. Required contact proofs are completed before identity authorization. The current tier contract is:

| Tier | Requirement |
| --- | --- |
| Tier 1 | BVN **or** NIN, using bank SMS OTP or the bank-hosted face route, with attributable account creation. |
| Tier 2 | Prembly interactive live face proof and the identity information required for the bank upgrade. Unavailable until the authenticated live-session adapter is validated. |
| Tier 3 | Address verification completed by the bank and tied to the submitted address and request. Unavailable until that correlation can be verified. |

An uncertain account-creation result remains under review. Do not delete the attempt or create another account blindly. An existing successful identity proof must not be replaced by another onboarding loop.

### How-to video

Everyone who writes to Zitch is sent the how-to video once, a few seconds after the reply to their message (`backend/whatsapp/how_to_video.py`, run by the worker every 5 seconds). No account, account number or PIN is needed. It is not sent to a suspended customer, to anyone who ever wrote "stop" or "unsubscribe", or while a person from support has the chat. The log says `how_to_video_sent` or `how_to_video_not_sent`.

The file is `backend/whatsapp/assets/zitch-how-to.mp4`. To change the video, replace the file and deploy. WhatsApp needs an MP4 under 16 MB with H.264 video (Main or Baseline profile, no B-frames) and AAC sound; `wallet/test_welcome_video.py` checks this.

Everyone who had WhatsApp linked when the video launched is queued once by migration `wallet.0040`, with or without an account number. They get it at once if they wrote in the last 24 hours, otherwise after their next message, for up to 30 days. The deploy log line `welcome_video_backfill` gives the numbers: `queued`, `wrote_today`, `chatted` (every number that has ever written) and `not_joined` (wrote but has no linked account, so is not queued).

### Unfinished sign-ups

When the bank does not answer a customer's BVN, the sign-up page tries again by itself for about four minutes. A customer who leaves before finishing is sent the "Continue" button once more (`backend/whatsapp/signup_reminder.py`, run by the worker every minute): an hour after they stopped, or, if the bank had failed, once it answers someone again or an hour passes without an error. Each customer gets one, ever, between 7am and 10pm and within 24 hours of their last message. It is not sent to anyone who has said "stop", to a suspended customer, to one support has to help, or while a person from support has the chat. The log says `wa_signup_link_bank_down`, `wa_signup_reminder_sent` or `wa_signup_reminder_not_sent`.

**Left the first form.** The sign-up form works for 15 minutes. A number that was sent it and writes again gets a new button, also after it has closed ("continue", "I'm stuck", "link has expired"). If it writes nothing more, it gets one message with the "Create account" button an hour after its last message, under the same limits as above. Someone who said "cancel" gets none. Kept in `SignupFormStart`; the log says `wa_signup_form_reminder_sent form=<row>`.

**Where people stop.** The sign-up page keeps on its link when it was first opened, the step it stands on and the last refusal on that step, as words only. Staff see them on the Sign-ups page. The log says:

- `wa_signup_link_opened user= at=`: the page was opened for the first time. `at=handoff` means it opened inside WhatsApp and had not moved to Chrome yet.
- `wa_signup_link_step user= at=`: the customer reached `bvn`, `bvn_code`, `bvn_face`, `nin`, `face` (the camera screen was opened), `address` or `pin`.
- `wa_signup_link_problem user= at= kind=`: `bank` (no answer), `refused`, `limit` (too many tries), `existing` (the bank already has an account for the BVN), `wait` (account number not ready) or `off`.
- `wa_signup_link_opened_late user=`: a button was tapped after its link had closed.

Links sent before this was added carry none of it. The Sign-ups page says how many people that leaves out.

**No money added yet.** A new customer (joined in the last 7 days) with an account number, a PIN and nothing ever paid in gets one reminder, 3 hours after they last wrote. Same limits as above: once, 7am to 10pm, inside the 24-hour window, never after "stop", never as a paid template. Code: `whatsapp/add_money.py`.

## Authorization and payment outcomes

PIN authorization and insertion into the execution queue occur atomically. Worker retries use the original durable action/reference and cannot create a second purchase. Queued unlocks require the same current linked channel and credential state; unlinking or changing credentials invalidates the queued unlock.

Opening-history holds, historical funding liabilities, account suspension and reversal evidence remain effective on both channels. A `legacy_funding_review` response hides funding instructions and blocks new spending; obsolete client actions cannot reactivate retired setup. Show total funds, available funds and review status consistently. A bank or provider timeout is not proof of payment failure and must not trigger an assumed refund.

Payment receipts and Flow completion screens must reflect the canonical ledger and any active reversal review. A “Done” screen must not convert an unresolved transaction into success.

## Operational checks before release

Run `python manage.py wema_preflight --strict` for the full declared scope. `--launch-scope core` explicitly excludes higher tiers and unsupported products; it still requires current successful financial-control evidence. A GO result cannot certify real-device delivery or bank settlement acceptance.

Verify authorized live signup/OTP, Tier 1 verification, account lookup, incoming credit, outgoing transfer/status, bill purchase/refund, delayed and duplicate callbacks, missed-notification recovery and customer receipts. Verify the matching bank and ledger entries and the current backup restore procedure.

Do not send customer test messages or initiate real-money transactions without a specified authorized recipient and test transaction. Credentials stay in the provider/deployment secret stores, never in chat or source control.

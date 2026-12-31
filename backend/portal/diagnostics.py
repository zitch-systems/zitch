"""The diagnostics, in the browser.

Everything ops needs to answer "why isn't this working" already existed — the
go-live preflight, the Wema probe, the bank-code comparison, the callback config,
the VTU balance, the SMS delivery test. All of it was reachable only with an
`Authorization: Bearer` header, which in practice means curl, which means a
terminal. An operator working from the Render dashboard and a browser could reach
exactly one of them (`/healthz`, the public one) and was otherwise blind.

So this is the same information rendered as a page inside Django admin. It adds no
new capability and no new data: every section calls the same function the HTTP
endpoint calls.

AUTH is the admin's own — `admin.site.admin_view` requires an authenticated staff
session, which is a stronger and better-audited gate than a shared bearer token
pasted between operators. There is deliberately no token here to leak.

Two things here leave the building, so both are POST-only behind their own
button — never something a page load can trigger — and both are audited. The SMS
test sends a real message and spends Termii credit. The Tier 2 route check sends
one request to the bank; it carries no account, no BVN, no NIN and no face, so
there is nothing in it to upgrade, but it is still a call to a partner in
production. The page opens for every operator, so each button asks for a role
first: a role that may message customers for the SMS, and settings for the bank
route.
"""
import json

from django.conf import settings
from django.http import HttpResponse
from django.utils.html import escape


def _section(title, body, *, note=""):
    return (f"<h2 style='margin:1.6rem 0 .3rem;font:600 15px/1.3 system-ui'>{escape(title)}</h2>"
            + (f"<p style='margin:.2rem 0 .5rem;color:#555;font:13px/1.45 system-ui'>{note}</p>"
               if note else "")
            + "<pre style='background:#f6f8fa;border:1px solid #dde;border-radius:6px;"
              "padding:10px;overflow:auto;font:12px/1.45 ui-monospace,monospace;"
              f"white-space:pre-wrap'>{escape(body)}</pre>")


def _json(value):
    try:
        return json.dumps(value, indent=2, default=str, ensure_ascii=False)
    except (TypeError, ValueError) as exc:      # a probe returning something odd
        return f"(unrenderable: {exc})"


def _safe(label, fn):
    """Run one probe. A failing probe must not take the whole page down — the page
    exists precisely for when something is broken."""
    try:
        return fn()
    except Exception as exc:                    # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}", "probe": label}


def _tier2_probe(request):
    """The Tier 2 route check, behind the button.

    Asked at most once a minute across the whole deploy: it is one request to a
    partner's production gateway, and an operator watching a failure will press a
    button more than once."""
    from django.core.cache import cache

    from portal.roles import caps_of
    from utility import wema
    from whatsapp.ops import record_audit

    if not caps_of(request.user)["settings"]:
        return _section("Tier 2 route — not checked",
                        "Your role can't send a request to the bank.")
    if not cache.add("diagnostics:tier2_probe", 1, 60):
        return _section("Tier 2 route — not checked",
                        "It was checked less than a minute ago. The bank is asked at most "
                        "once a minute, however many operators are on this page.")
    record_audit("diagnostics.tier2_probe", actor=request.user)
    result = _safe("tier2_route", wema.tier2_route_probe)
    return _section("Tier 2 upgrade route — result", _json(result),
                    note="Read <code>verdict</code> first. <code>answered_by: service</code> "
                         "means the bank's own Tier 2 service answered and the route is "
                         "working — the refusal in <code>bank_message</code> is only because "
                         "the request was deliberately empty. <code>gateway</code> or "
                         "<code>nothing</code> means the request never got that far, which "
                         "is what a customer's failed Tier 2 check looks like.")


def diagnostics_view(request):
    import io

    from django.core.management import call_command

    from common.http import mask_pii
    from portal.roles import caps_of
    from utility import wema
    from utility.providers import sms_live, sms_probe, vas_can_settle, vtu_live
    from whatsapp.ops import record_audit

    parts = []
    sent = ""

    # --- the actions that leave the building ----------------------------------
    if request.method == "POST" and "tier2_probe" in request.POST:
        sent = _tier2_probe(request)
    elif request.method == "POST" and request.POST.get("sms_to") and not caps_of(request.user)["broadcast"]:
        sent = _section("SMS delivery test — not sent", "Your role can't send a test SMS.")
    elif request.method == "POST" and request.POST.get("sms_to"):
        phone = "".join(c for c in request.POST["sms_to"] if c.isdigit())[:14]
        record_audit("diagnostics.sms_test", actor=request.user, target=mask_pii(phone))
        result = _safe("sms", lambda: sms_probe(phone))
        sent = _section("SMS delivery test — result", _json(result),
                        note="A real message was sent (or attempted). "
                             "<b>Accepted is not delivered</b>: if this says accepted but no "
                             "handset rings, the sender ID is not DND-whitelisted.")

    # --- readiness ------------------------------------------------------------
    from utility.launch_readiness import financial_controls_report

    parts.append(_section(
        "Financial controls", _json(financial_controls_report()),
        note="Read-only integrity, bank reconciliation and settlement evidence. "
             "Unresolved historical liabilities remain in review."))

    buf = io.StringIO()
    ready = True
    try:
        call_command("wema_preflight", stdout=buf, stderr=buf)
    except SystemExit:
        ready = False
    except Exception as exc:                    # noqa: BLE001
        ready = False
        buf.write(f"\npreflight could not run: {type(exc).__name__}: {exc}")
    parts.append(_section(
        f"Partnership preflight — {'READY' if ready else 'NOT READY'}", buf.getvalue(),
        note="The same <code>manage.py wema_preflight</code>. GATE lines block real money; "
             "the rest degrade a non-money feature."))

    # --- rails ----------------------------------------------------------------
    parts.append(_section("Wema / ALAT", _json(_safe("wema", wema.wema_diagnostics)),
                          note="<code>status: simulation</code> means every Wema call is mocked "
                               "regardless of the keys — clear <code>WEMA_SIMULATION</code> for "
                               "real calls."))
    parts.append(_section(
        "SMS (Termii)",
        _json({"sms_live": _safe("sms_live", sms_live),
               "sender_id": settings.TERMII.get("SENDER_ID", ""),
               "channel": settings.TERMII.get("CHANNEL", ""),
               "base_url": settings.TERMII.get("BASE_URL", "")}),
        note="<code>sms_live: false</code> means mock mode — nothing is sent and the code is "
             "not logged anywhere, so nobody receives an OTP."))
    parts.append(_section(
        "Bank bill payments (airtime / data / bills)",
        _json({"biller_live": _safe("biller", vtu_live),
               "airtime_settleable": _safe("airtime_settleable",
                                           lambda: vas_can_settle("airtime")),
               "bills_settleable": _safe("bills_settleable",
                                         lambda: vas_can_settle("bill"))}),
        note="Wema Partnership provides these bill-payment services. A <code>settleable</code> that reads "
             "<code>false</code> means purchases of that product are REFUSED before any "
             "debit (the customer is not charged): ALAT's status check answers with a bare "
             "integer this deploy has no legend for, so a <code>PROCESSING</code> purchase "
             "could never be settled or refunded. The reason names the env var to set."))

    # The channel most likely to be "just not responding" with nothing in any log:
    # the webhook acks 200 and queues, and a SEPARATE service does the replying.
    from whatsapp.health import whatsapp_diagnostics
    parts.append(_section(
        "WhatsApp", _json(_safe("whatsapp", whatsapp_diagnostics)),
        note="Read <code>verdict</code> first. <code>webhook.ever_accepted_a_call: false</code> "
             "means Meta has never reached us — no setting below the webhook can explain the "
             "silence, so check the callback URL and its <code>messages</code> subscription in "
             "the Meta dashboard. <code>worker_appears_stalled: true</code> means queued "
             "messages are FAILING (the web service drains the queue itself after every "
             "callback) — open them in "
             "<a href='../whatsapp/wamessagelog/?processed_at__isnull=1'>the message log</a> "
             "and read <code>processing_error</code>, or run “Process now”."))

    # --- the buttons ----------------------------------------------------------
    form = (
        "<h2 style='margin:1.6rem 0 .3rem;font:600 15px/1.3 system-ui'>Check the Tier 2 "
        "route</h2>"
        "<p style='margin:.2rem 0 .5rem;color:#555;font:13px/1.45 system-ui'>"
        "Sends the bank one Tier 2 upgrade request with every field empty, to see whether "
        "its Tier 2 service answers at all. Nothing in the request can upgrade anyone: it "
        "carries no account number, no BVN, no NIN and no face. Use it when customers' "
        "Tier 2 checks are failing and you need to know whether the bank has fixed its "
        "side, without asking a customer to stand in front of a camera again.</p>"
        "<form method='post' style='margin:0 0 1.2rem'>"
        f"<input type='hidden' name='csrfmiddlewaretoken' value='{escape(request.META.get('CSRF_COOKIE', ''))}'>"
        "<button type='submit' name='tier2_probe' value='1' style='padding:7px 14px;border:0;"
        "border-radius:6px;background:#0FA295;color:#fff;font:600 13px system-ui;"
        "cursor:pointer'>Check the route</button></form>")
    form += (
        "<h2 style='margin:1.6rem 0 .3rem;font:600 15px/1.3 system-ui'>Send a test SMS</h2>"
        "<p style='margin:.2rem 0 .5rem;color:#555;font:13px/1.45 system-ui'>"
        "Sends a real message and spends Termii credit, so it only ever happens on this "
        "button — never on a page load.</p>"
        "<form method='post' style='margin:0 0 .6rem'>"
        f"<input type='hidden' name='csrfmiddlewaretoken' value='{escape(request.META.get('CSRF_COOKIE', ''))}'>"
        "<input name='sms_to' placeholder='08030000000' "
        "style='padding:7px 9px;border:1px solid #bbb;border-radius:6px;font:13px system-ui'>"
        "<button type='submit' style='margin-left:.4rem;padding:7px 14px;border:0;"
        "border-radius:6px;background:#0FA295;color:#fff;font:600 13px system-ui;"
        "cursor:pointer'>Send</button></form>")

    body = (
        "<div style='max-width:900px;margin:0 auto;padding:1.2rem 1rem 3rem'>"
        "<h1 style='font:700 20px/1.3 system-ui;margin:0 0 .2rem'>Diagnostics</h1>"
        "<p style='color:#555;font:13px/1.5 system-ui;margin:.2rem 0 1rem'>"
        "The same checks as <code>/preflight</code> and the <code>*-diagnose</code> endpoints, "
        "without needing a terminal. Read-only apart from the two buttons below. "
        "Secrets are never shown.</p>"
        + sent + "".join(parts) + form +
        "<p style='color:#777;font:12px/1.5 system-ui;margin-top:1.4rem'>"
        "Bank codes: <a href='../transfers/bank/'>Banks</a> → “Sync bank codes from the payout "
        "rail”. Wallets: <a href='../wallet/wallet/'>Wallets</a> → reconnect or clear a funding "
        "account. Failed payouts: <a href='../wallet/transaction/?transaction_status__exact=Failed'>"
        "Transactions</a> → “Why it failed”. Silent WhatsApp chats: "
        "<a href='../whatsapp/conversationstate/?status__exact=human'>Conversations</a> → "
        "“Return to bot”.</p></div>")
    return HttpResponse(body)

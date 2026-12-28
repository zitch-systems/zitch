"""Short questions answered from where the customer really stands, without the model:
"Link has expired", "Like which time??", "Can I use the bank now?" (28 Dec 2026).

whatsapp.understanding says what a message asks. This says what is true, and sends it.
Nothing here starts, changes or drops a payment. An unfinished sign-up is always
answered first and only with its own button, so Tier 2 is never mentioned to it.
"""
import re
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from . import guidance, understanding
from .pin_words import PIN_IN_CHAT

#: How far back the link in "the link has expired" is looked for.
LINK_SENT_WITHIN = timedelta(hours=24)
#: A PIN reset this recently out of time is the one "the link" was about.
RESET_WITHIN = timedelta(hours=1)
#: What Zitch wrote this recently is what "when?" is about.
SAID_WITHIN = timedelta(minutes=30)
#: A payment older than this is asked about by name, or reported as a problem.
PAYMENT_WITHIN = timedelta(hours=24)

SECURE_NOW = "Contact our support team now so they can secure your account."
NO_LINK = "There is no open link right now. What would you like to do?"
CREATING = ("⏳ *Your account number is still being created.*\n\nWe'll message you here as soon as "
            "it's ready. You don't need to do anything.")
NOT_YET = ("⏳ *Not yet.* Your account number is still being created. We'll message you here as "
           "soon as it's ready.")
TIER3_PENDING = ("⏳ *Tier 3 is pending.*\n\nThe address check can take up to 5 days. You don't need "
                 "to send it again.")
ADDRESS_PAGE = "*Upgrade to Tier 3*\nEnter your home address. Your bank verifies it."
RECEIVE_ONLY = "✅ You can receive money now.\n\n"
OWN_LIMIT_ZERO = ("You've set your own limit to ₦0, so payments are off. Our support team can help "
                  "you change it.")
LIMIT_USED = ("✅ Your account is ready, but you've used today's transfer limit. You can receive "
              "money now and send again tomorrow.")
_VERIFY = [("verify identity", "Verify identity")]


#: The payment is called off, or goes to the wrong place, whatever else is said about
#: its page. "e no gree open" and "the page is showing error" are only about the page.
_CALLS_IT_OFF = re.compile(
    r"(?<!don't )(?<!dont )(?<!didn't )(?<!didnt )(?<! not )(?<!never )(?<!did you )\bcancel\b"
    r"(?! (?:button|link|page)\b)(?!(?<=\bno cancel) am\b)"
    r"|\babort\b|\bnever ?mind\b|\b(?:leave|forget|stop) (?:it|am|that|this)\b"
    r"|^stop\b(?! (?:sending|the link|the page)\b)"
    r"|(?<!you )(?<!una )\b(?:don't|dont|do not|no) send "
    r"(?:it|am|that|this|again|money|anything|the (?:money|payment|transfer))\b"
    r"|\b(?:don't|dont|do not|no|no longer|not) (?:want|wan) (?:to )?"
    r"(?:send|pay|transfer|buy|do|continue|proceed|it|this|am|again)\b(?! to\b)"
    r"|\bwrong (?:person|account|acct|name|bank|number|amount|guy|man|woman|recipient|"
    r"beneficiary|details)\b"
    r"|\bnot the (?:right|correct) (?:person|account|name|bank)\b")
_NOT_THEM = re.compile(r"\b(?:not|no be) (?:to |for )?(?!the\b)([a-z]{3,})")


def calls_it_off(pa, text: str) -> bool:
    """Whether a message about a page that will not open also cancels what the page is
    for, or says it is for the wrong person: "not Ada, the page is not opening"."""
    low = " ".join(text.lower().replace("’", "'").split())
    name = re.findall(r"[a-z]+", str((pa.payload or {}).get("name") or "").lower())
    return bool(_CALLS_IT_OFF.search(low)) or any(m[1] in name for m in _NOT_THEM.finditer(low))


def with_nothing_open(user, msisdn: str, text: str, convo) -> bool:
    """Answer one of these questions when no step is open. False when it is none of
    them, or the answer is not known here: the assistant takes it as before."""
    from . import router

    kind = understanding.fixed_request(text)
    if kind:
        return _fixed(user, msisdn, kind)
    trouble = understanding.link_trouble(text)
    if trouble:
        return fresh_link(user, msisdn, sure=trouble == "sure")
    checks = understanding.asks_checks(text)
    if checks or understanding.asks_when(text):
        if status(user, msisdn, convo, checks=checks, bare=understanding.bare_how_far(text)):
            return True
        if checks:
            router._start_kyc(user, msisdn)     # what is done, and the next check
        return checks
    if understanding.asks_ready(text):
        return ready(user, msisdn)
    said = guidance.answer(msisdn, text)
    if said:
        return _in_english(user, msisdn, said)
    return small(user, msisdn, understanding.small_question(text)
                 or ("connected" if understanding.says_has_account(text) else ""))


def _fixed(user, msisdn: str, kind: str) -> bool:
    """A short request that needs no assistant."""
    from . import router, signup_web

    if kind == "thanks":
        router.reply(msisdn, router.ANYTIME)
    elif kind == "verify":
        if signup_web._must_finish(user):
            return signup_web.nudge(user, msisdn, "ready")
        router._start_kyc(user, msisdn)
    else:
        router._do_support(
            msisdn, SECURE_NOW if kind == "urgent" else "",
            [("reset pin", "Reset PIN")] if kind == "pin" and user.transaction_pin else None)
    return True


def beside(pa, user, msisdn: str, text: str, convo) -> bool:
    """The same with a step open. The step stays as it was, and False leaves the
    message to it."""
    from . import router
    from .flows import FLOW_BILL_STATE, FLOW_FORM_STATE, FLOW_ID_STATE, FLOW_PIN_STATE, FLOW_VTU_STATE

    # "English" is heard at every step; another language not where a name is asked.
    deaf = (pa.state in (router.EXECUTING_STATE, router.BENEFICIARY_NAME_STATE)
            and understanding.language_request(text) != "en")
    said = "" if deaf else guidance.answer(msisdn, text, naming_someone=True)
    if said:
        router.reply(msisdn, said)
        return True
    kind = "" if pa.state == router.BENEFICIARY_NAME_STATE else understanding.fixed_request(text)
    if kind == "urgent":            # a stolen phone cannot wait for the step to end
        router._do_support(msisdn, SECURE_NOW)
        return True
    if kind == "thanks" and pa.state == FLOW_PIN_STATE:
        _card_waiting(pa, msisdn)
        return True
    trouble = understanding.link_trouble(text)
    checks = understanding.asks_checks(text)
    when = checks or understanding.asks_when(text)
    asks = when or understanding.asks_ready(text)
    if pa.action_type == "clarify":
        return False                # the answer to the question that is open
    if (pa.state == FLOW_PIN_STATE and understanding.money_and_page(text)
            and not re.search(r"\b(?:cancel|stop)\b", text, re.I)):
        _card_waiting(pa, msisdn)   # "error" in it must not read as a cancel
        return True
    if not (trouble or asks):
        topic = understanding.small_question(text)
        # An open identity form is asking for the number, whoever this is.
        said = _said(topic, None if pa.state == FLOW_ID_STATE and topic in ("private", "lost_number")
                     else user)
        if not said or pa.state not in (FLOW_PIN_STATE, FLOW_FORM_STATE, FLOW_VTU_STATE,
                                        FLOW_BILL_STATE, FLOW_ID_STATE):
            return False
        router.reply(msisdn, said)
        return True
    if trouble and pa.state in (FLOW_PIN_STATE, FLOW_FORM_STATE, FLOW_VTU_STATE, FLOW_BILL_STATE,
                                FLOW_ID_STATE) and calls_it_off(pa, text):
        if pa.state == FLOW_PIN_STATE:
            router._advance(pa, user, msisdn, "cancel")
        else:
            router.handle_inbound(msisdn, "cancel")
        return True
    if pa.state == FLOW_PIN_STATE:
        if trouble:
            _card_again(pa, user, msisdn)
        elif not when and router._pending_reply_kind(text) == "proceed":
            return False            # "can I transfer now" under the card: this payment
        else:
            _card_waiting(pa, msisdn)
        return True
    if trouble:
        return _form_again(pa, user, msisdn)
    if pa.state == FLOW_ID_STATE:
        router.reply(msisdn, "Not yet. Finish the step on the secure screen first.")
        return True
    if pa.state in (FLOW_FORM_STATE, FLOW_VTU_STATE, FLOW_BILL_STATE) or pa.action_type == "transfer":
        if not when:
            return ready(user, msisdn)
        return status(user, msisdn, convo, checks=checks, bare=understanding.bare_how_far(text))
    return False


# --------------------------------------------------------------------------- #
# small questions with one true answer
# --------------------------------------------------------------------------- #
_SMALL = {
    "private": ("You're right to be careful. Never type your BVN in this chat. Enter it only on "
                "the secure page, so your bank can confirm it's you."),
    "both": "You need both your BVN and NIN to finish. Enter them only on the secure page.",
    "lost_number": ("The bank sends the code to the phone number on your BVN. If you no longer "
                    "have that number, {}message our support team."),
    "email": ("You can't confirm your email in this chat. Our support team can help with it."),
    "referral": ("There is no referral offer I can confirm right now. If you saw one, our support "
                 "team can help."),
    "connected": "✅ Your Zitch account is already connected here.",
    # Said only to someone who asks. No link: the app is not in a store yet.
    "app": ("📱 Yes, Zitch has a mobile app. It shows the same balance and uses the same PIN. You "
            "don't need it to use Zitch here on WhatsApp."),
}
_SMALL["get_app"] = _SMALL["app"] + "\n\nOur support team can help you get it."
_FACE_FIRST = "use the face check on the same page instead, or "
_WITH_CONTACT = ("lost_number", "email", "referral", "get_app")


def _said(topic: str, user=None) -> str:
    """The answer, or "" when it is not true for this customer: someone verified has
    given a BVN already, and only a sign-up needs both numbers."""
    from . import router, signup_web

    if topic == "pin_typed":
        return PIN_IN_CHAT
    if user is not None and topic in ("private", "only_one", "no_bvn", "lost_number"):
        if user.tier1_identity_verified and not signup_web._must_finish(user):
            return ""
        if topic in ("only_one", "no_bvn") and not signup_web._must_finish(user):
            return ""
    said = _SMALL.get("both" if topic in ("only_one", "no_bvn") else topic, "")
    if topic == "lost_number":
        said = said.format(_FACE_FIRST if router._face_step_available() else "")
    contact = router._support_block() if topic in _WITH_CONTACT else ""
    return f"{said}\n\n{contact}" if said and contact else said


def small(user, msisdn: str, topic: str) -> bool:
    """Answer a connected customer with nothing open."""
    from . import router, signup_web

    said = _said(topic, user)
    if not said:
        return False
    if signup_web._must_finish(user):
        return signup_web.nudge(user, msisdn, *(("code",) if topic == "pin_typed" else ("said", said)))
    if topic == "email":
        # A connected customer can prove their own inbox here; only someone with
        # no account yet (not_connected) still gets the support answer.
        router.start_email_check(user, msisdn)
        return True
    if topic == "pin_typed":
        router.reply_buttons(msisdn, f"{said}\n\nIf someone may have seen it, reset your PIN.",
                             [("reset pin", "Reset PIN")])
    elif topic in ("private", "lost_number"):
        router.reply_buttons(msisdn, said, _VERIFY)
    else:
        router.reply(msisdn, said + ("\n\n" + router.menu_text() if topic == "connected" else ""))
    return True


def _in_english(user, msisdn: str, said: str) -> bool:
    """A language was asked for: `said`, over whatever comes next here."""
    from . import router, signup_web

    if signup_web._must_finish(user):
        return signup_web.nudge(user, msisdn, "said", said)
    router.reply(msisdn, f"{_choose(said)}\n\n{router.menu_text(header=False)}")
    return True


def language(user, msisdn: str, name: str) -> bool:
    """The same when the model read which language was asked for."""
    code = next((c for c, known in understanding.LANGUAGES.items() if known.lower() == name), "")
    return bool(code) and _in_english(user, msisdn, guidance.choose(msisdn, code))


def _choose(said: str) -> str:
    return said + guidance.CHOOSE_BELOW if said == guidance.ENGLISH_ONLY else said


def not_connected(msisdn: str, text: str, ob=None) -> bool:
    """The same for a number with no account here yet: over the welcome's two
    choices, or over the sign-up form (`ob`) it is filling in."""
    from . import router

    said = (guidance.answer(msisdn, text, naming_someone=ob is not None)
            or _said(understanding.small_question(text)))
    if not said:
        return False
    if ob is None:
        router._signup_choice(msisdn, _choose(said))
    elif not router._again_with_warning(msisdn, said, "Continue sign-up",
                                        lambda lead: router.send_signup_resume(ob, lead)):
        router.reply(msisdn, f"{said}\n\n{router._SIGNUP_NOT_REOPENED}")
    return True


# --------------------------------------------------------------------------- #
# a link, card or form that will not open
# --------------------------------------------------------------------------- #
def fresh_link(user, msisdn: str, *, sure: bool) -> bool:
    """What the last link was for, again. A bare "e no gree open" (not `sure`) is only
    answered when there was one."""
    from . import router, signup_web

    if signup_web._must_finish(user):
        return signup_web.nudge(user, msisdn, "trouble")
    tier = _last_link(user, msisdn)
    if tier == 2 and user.tier >= 2:
        router.reply(msisdn, f"✅ You're already Tier {user.tier}.")
        return True
    if tier == 2 or (tier is None and _tier2_unsettled(user)):
        router._tier2_from_chat(user, msisdn)
        return True
    if tier == 3:
        _address_page(user, msisdn)
        return True
    if not sure:
        return False
    if "account" in pending(user):
        router.reply(msisdn, guidance.say(msisdn, "waiting", CREATING))
        return True             # they have finished: no page is left to open
    router.reply_buttons(msisdn, NO_LINK, [*_VERIFY, ("reset pin", "Reset PIN")])
    return True


def expired_reset(user, msisdn: str, text: str) -> bool:
    """A PIN reset that ran out of time while its page would not open starts again,
    in place of "that session expired, reply reset pin"."""
    from . import router

    if not understanding.link_trouble(text):
        return False
    stale = router._expired_actions(msisdn).order_by("-created").first()
    if (stale is None or stale.action_type != "setpin"
            or stale.expires_at < timezone.now() - RESET_WITHIN):
        return False
    router._expired_actions(msisdn).delete()
    router._start_pin_reset(user, msisdn)
    return True


def _last_link(user, msisdn: str) -> int | None:
    """The tier of the last verification link sent here, used or not."""
    from .models import PendingAction

    row = (PendingAction.objects
           .filter(user=user, msisdn=msisdn, action_type="verification_web",
                   created__gte=timezone.now() - LINK_SENT_WITHIN)
           .order_by("-created").first())
    tier = (row.payload or {}).get("tier") if row else None
    return tier if tier in (2, 3) else None


def _tier2_unsettled(user) -> bool:
    """A Tier 2 check the bank turned down, or has not answered. Someone who never
    started one is not sent to it: tier2_claim_state cannot tell the two apart."""
    from .verification_web import tier2_ongoing

    return user.tier < 2 and (user.tier2_review == "rejected" or tier2_ongoing(user))


def _address_page(user, msisdn: str) -> None:
    """The Tier 3 page again. The saved address is not sent to the bank from here:
    the customer reported a link, and asked for nothing else."""
    from accounts.views import tier3_claim_state

    from . import router, verification_web

    state = tier3_claim_state(user)
    if state == "done":
        return router.reply(msisdn, "✅ You are already on Tier 3.")
    if state == "processing":
        return router.reply(msisdn, TIER3_PENDING)
    if state == "ready":
        return router._offer_tier_upgrade(user, msisdn)
    verification_web.send_address_page(user, msisdn, ADDRESS_PAGE)


def _card_again(pa, user, msisdn: str) -> None:
    from . import router

    if pa.action_type != "setpin":
        return router._resend_pin_card(pa, user, msisdn)
    if not router._send_pin_reset_card(pa, user, msisdn):
        router.reply(msisdn, router._RESET_CARD_NOT_SENT)


def _card_waiting(pa, msisdn: str) -> None:
    from . import router

    if pa.action_type == "setpin":
        said = "🔐 Your PIN reset is still open. Tap the button on the secure screen I sent to finish."
    elif not router._still_open(pa):
        said = router.PAYMENT_GOING_THROUGH     # its PIN passed while this was being read
    else:
        said = router._UNLOCK_WAITING if pa.action_type == "unlock" else router._CARD_WAITING
    router.reply(msisdn, said)


def _form_again(pa, user, msisdn: str) -> bool:
    """An open form that will not load, sent again. It has moved no money."""
    from . import release2, release3, router
    from .flows import FLOW_BILL_STATE, FLOW_FORM_STATE, FLOW_ID_STATE, FLOW_VTU_STATE

    if pa.state == FLOW_FORM_STATE:
        router._start_transfer(user, msisdn)
        return True
    if pa.state == FLOW_VTU_STATE:
        kind = "data" if str(pa.payload.get("vtu_kind") or pa.action_type) == "data" else "airtime"
        return bool(release3.start_vtu_form(user, msisdn, kind))
    if pa.state == FLOW_BILL_STATE:
        return bool(release2.start_bill_form(user, msisdn))
    if pa.state == FLOW_ID_STATE:
        return _identity_form_again(pa, msisdn)
    return False


def _identity_form_again(pa, msisdn: str) -> bool:
    """The page this step is on: the BVN or NIN, the email address, or a code. All of
    them were sent as the page for the number, which asked for an "ACCOUNT_OTP"."""
    from . import router
    from .flows import ACCOUNT_OTP

    step = str(pa.payload.get("id_kind") or "").lower()
    if step == ACCOUNT_OTP:
        sent = router._send_account_otp_flow(pa)
    elif step == "email":
        code = pa.payload.get("id_step") == "code"
        sent = router._send_email_flow(pa, "code" if code else "address")
        if not code:
            return bool(sent)
    elif pa.payload.get("id_otp_hash"):
        sent = router._send_identity_code_flow(pa)
    else:
        return bool(router._send_identity_flow(
            pa, "nin" if step == "nin" else "bvn",
            fallback_state=router._identity_fallback_state(pa)))
    if not sent:
        router.reply(msisdn, "Type the 6-digit code from your message here.")
    return True


# --------------------------------------------------------------------------- #
# "when?"
# --------------------------------------------------------------------------- #
def status(user, msisdn: str, convo, *, checks: bool = False, bare: bool = False) -> bool:
    """Say what is still pending: what Zitch wrote about last, else the first of the
    account number, the last payment, Tier 2 and Tier 3. False when nothing is.
    `checks` leaves the payment out: it was not what they asked. A `bare` "how far"
    is a greeting unless what Zitch wrote last is still pending."""
    from . import signup_web

    if signup_web._must_finish(user):
        return signup_web.nudge(user, msisdn, "ready")
    waiting = [topic for topic in pending(user) if not (checks and topic == "transfer")]
    if not waiting:
        return False
    said = last_topic(msisdn)
    if bare and said not in waiting:
        return False
    _tell(said if said in waiting else waiting[0], user, msisdn, convo)
    return True


def pending(user) -> list:
    """What this customer is waiting for, as topic words: "account", "transfer",
    "tier 2", "tier 3". Money comes before a check."""
    from accounts.views import tier3_claim_state
    from wallet.identity import accepted_identity_pending

    return [topic for topic, waiting in (
        ("account", lambda: not _has_number(user) and accepted_identity_pending(user)),
        ("transfer", lambda: _pending_payment(user) is not None),
        ("tier 2", lambda: _tier2_unsettled(user)),
        ("tier 3", lambda: user.tier >= 2 and tier3_claim_state(user) == "processing"),
    ) if waiting()]


#: Read in this order: a Tier 2 message also says "your account works as normal".
_TOPICS = (("tier 2", re.compile(r"\btier 2\b", re.I)), ("tier 3", re.compile(r"\btier 3\b", re.I)),
           ("account", re.compile(r"\baccount (?:number|setup)\b", re.I)),
           ("transfer", re.compile(r"\b(?:payment|transfer)\b", re.I)))


def last_topic(msisdn: str) -> str:
    """One word for what Zitch last wrote about here, or "". Never the words themselves."""
    from .models import WaMessageLog

    said = (WaMessageLog.objects
            .filter(msisdn=msisdn, direction=WaMessageLog.OUT, sent_by_agent=False,
                    created__gte=timezone.now() - SAID_WITHIN)
            .order_by("-created", "-pk").values_list("text", flat=True).first()) or ""
    return next((topic for topic, words in _TOPICS if words.search(said)), "")


def _has_number(user) -> bool:
    from wallet.models import Wallet

    return Wallet.objects.filter(user=user).exclude(account_number="").exists()


def _pending_payment(user):
    from wallet.models import Transaction

    return (Transaction.objects
            .filter(user=user, direction=Transaction.OUT, transaction_status=Transaction.PENDING,
                    created__gte=timezone.now() - PAYMENT_WITHIN)
            .order_by("-created").first())


def _tell(topic: str, user, msisdn: str, convo) -> None:
    from . import router

    if topic == "account":
        return router.reply(msisdn, guidance.say(msisdn, "waiting", CREATING))
    if topic == "tier 2":
        return router._tier2_from_chat(user, msisdn)     # asks the bank for its answer first
    if topic == "tier 3":
        return router.reply(msisdn, TIER3_PENDING)
    txn = _pending_payment(user)
    service = str(getattr(txn, "service", ""))
    what = "last transfer" if service.startswith("Transfer to ") else "last payment"
    if service.startswith("Transfer to ") and not router._needs_reauth(convo):
        what = f"{router._money(txn.amount)} transfer to {service[len('Transfer to '):]}"
    router.reply(msisdn, f"⏳ Your {what} is still processing. We'll message you here once it's "
                         "confirmed.")


# --------------------------------------------------------------------------- #
# "Can I use the bank now?"
# --------------------------------------------------------------------------- #
def ready(user, msisdn: str) -> bool:
    """What the account can do today, or the one real thing it is waiting for. The
    balance is not shown, so no PIN is asked for."""
    from accounts.views import _limit_state
    from common.http import _pin_lock_message, unverified_error
    from wallet.identity import accepted_identity_pending

    from . import router, signup_web
    from .money_questions import _left_today, _whole

    if signup_web._must_finish(user):
        return signup_web.nudge(user, msisdn, "ready")
    funding = router.customer_funding_account(user)
    if not funding.get("has_account"):
        if funding.get("migration_message"):
            router.reply(msisdn, funding["migration_message"])
        elif not _has_number(user) and accepted_identity_pending(user):
            router.reply(msisdn, guidance.say(msisdn, "waiting", NOT_YET))
        else:
            router._do_add_money(user, msisdn)      # carries the setup on, or says why it cannot
        return True
    if not user.transaction_pin:
        router.reply_buttons(msisdn, RECEIVE_ONLY + "To send money, set your PIN first.",
                             [("reset pin", "Set PIN")])
        return True
    held = (unverified_error(user) or router.bank_spend_error(user, Decimal("0"))
            or funding.get("migration_message")
            or user.pin_locked and _pin_lock_message(user)
            or user.self_txn_limit is not None and user.self_txn_limit <= 0 and OWN_LIMIT_ZERO)
    if held and not user.tier1_identity_verified:
        router.reply_buttons(msisdn, RECEIVE_ONLY + "To send money, verify your identity first.", _VERIFY)
        return True
    if held:
        router.reply(msisdn, RECEIVE_ONLY + held)
        return True
    daily = Decimal(_limit_state(user)["daily_transfer_limit"])
    if _left_today(user, daily)[1] <= 0:
        router.reply(msisdn, LIMIT_USED)
        return True
    can = ["receive money", "send money"]
    if funding.get("bill_payments_available"):
        can += ["buy airtime and data", "pay bills"]
    router.reply(msisdn, "✅ *Yes, your account is ready.*\n\n"
                         f"You can {', '.join(can[:-1])}{',' if len(can) > 2 else ''} and {can[-1]}. "
                         f"Your limit is {_whole(daily)} a day.\n\n"
                         "Reply *2* to send money or *7* for your account details.")
    return True

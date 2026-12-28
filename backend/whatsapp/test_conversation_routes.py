"""What each message leads to, in every state a chat can be in (28 Dec 2026).

One row is (state, route, messages). A route is some words the customer must see. The
whole table is run with the assistant off, and again with it on and answering nothing
useful: a fixed answer must never have waited for it. Whatever is open stays open unless
the row says it ends, and no row may move money.

Every message goes through the real sender as far as WhatsApp's own request, so the words
and buttons here are the ones sent. Invented people and numbers only.
"""
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from wallet import views as wallet_views
from wallet.models import Transaction, Wallet, WemaProvisioningAttempt
from wallet.services import get_or_create_wallet

from . import router, signup_web
from .flows import FLOW_FORM_STATE, FLOW_PIN_STATE, FLOW_SIGNUP_STATE, FLOW_VTU_STATE
from .models import ConversationState, PendingAction, SystemSetting, WaOnboarding, WhatsAppLink
from .test_chat_followups import BANKS
from .test_flows import MSISDN, _make_user
from .test_release4 import SIGNUP_ON
from .tests import give_account

NUMBER, ACCOUNT = "0100000123", "0123450099"
CARD = {"amount": "5000", "account": ACCOUNT, "bank_code": "044", "bank_name": "Access Bank",
        "name": "BOLA ADE", "pin_attempts": 0}
#: Beside these, a payment or a purchase is open and must not be lost.
KEEPS = {"C", "F", "V", "W", "WA", "WB", "RP", "X"}


class Phone:
    """One customer's phone: what they type, and what arrives."""

    def __init__(self, msisdn=MSISDN):
        self.msisdn, self.got = msisdn, []

    def post(self, _url, json=None, **_kw):
        json = json or {}               # an uploaded picture carries none
        said = json.get("interactive") or {}
        action = said.get("action") or {}
        if json.get("type") in ("text", "interactive"):
            self.got.append({
                "text": (json.get("text") or said.get("body") or {}).get("body")
                or (said.get("body") or {}).get("text", ""),
                "buttons": [b["reply"]["title"] for b in action.get("buttons") or []]
                + [r["title"] for s in action.get("sections") or [] for r in s["rows"]],
                "cta": (action.get("parameters") or {}).get("display_text")
                or (action.get("parameters") or {}).get("flow_cta", ""),
                "header": (said.get("header") or {}).get("text", ""),
                "video": bool((said.get("header") or {}).get("video"))})
        elif json.get("type") in ("image", "document", "video"):
            kind = json["type"]
            self.got.append({"text": json[kind].get("caption") or f"({kind})", "buttons": [],
                             "cta": "", "header": "", "video": kind == "video"})
        return SimpleNamespace(ok=True, status_code=200, content=b"{}", json=lambda: {
            "id": "media-1", "messages": [{"id": f"wamid.{len(self.got)}"}]})

    def say(self, text, voice=False):
        self.got.clear()
        with router.spoken(voice):
            router.handle_inbound(self.msisdn, text)
        return list(self.got)

    @staticmethod
    def read(got) -> str:
        """Everything on the screen, buttons included."""
        return "\n".join("\n".join([m["header"], m["text"], *(f"[{b}]" for b in m["buttons"]),
                                    f"[{m['cta']}]" if m["cta"] else ""]) for m in got)


LIVE = {"MODE": "live", "TOKEN": "t", "PHONE_NUMBER_ID": "1", "BUSINESS_NUMBER": "2348000000000",
        "BASE_URL": "https://graph.example.test", "VERIFY_TOKEN": "", "APP_SECRET": "",
        "ALLOW_CHAT_SIGNUP": True}
FLOW = {**SIGNUP_ON, "FLOW_ID": "1", "PRIVATE_KEY": "k", "SIGNUP_LINK": True,
        "VTU_ONE_SCREEN": True, "LOGIN_ONE_SCREEN": True}


@override_settings(
    WHATSAPP=LIVE, WHATSAPP_FLOW=FLOW, SECURE_SSL_REDIRECT=False, RATELIMIT_ENABLE=False,
    WA_REAUTH_IDLE_MINUTES=60, BANK_ACCOUNT_PROVIDER="partnership", WEMA_PARTNERSHIP_MODE="active",
    ZITCH_LINKS={"API_BASE": "https://zitch.example.test", "SUPPORT_WA": "2340000000000"})
class ConversationCase(TestCase):

    def setUp(self):
        cache.clear()
        self.phone = Phone()
        self.enterContext(patch("whatsapp.providers._graph", return_value=self.phone))
        self.enterContext(patch("requests.sessions.Session.request",
                                side_effect=AssertionError("Unexpected network call")))
        self.enterContext(patch("utility.providers.send_sms", return_value={"success": True}))
        self.enterContext(patch.object(router, "payout_resolve_account", return_value={
            "success": True, "name": "BOLA ADE", "mock": True}))
        self.enterContext(patch("wallet.views.tier2_face_available", return_value=True))
        self.enterContext(patch.object(wallet_views.wema_provider, "get_kyc_status", return_value={
            "success": True, "tier": "Tier 1", "name": "ADA EZE"}))
        self.enterContext(patch("wallet.address_verification.tier3_address_capability",
                                return_value={"tier3_address_available": True}))
        self.user = _make_user()
        give_account(self.user, NUMBER)
        from transfers.models import Bank

        for code, name, bank_code, popular in BANKS:
            Bank.objects.create(code=code, name=name, bank_code=bank_code, popular=popular,
                                active=True, color="#000")

    # --- where the customer is ------------------------------------------------ #
    def change(self, **fields):
        User.objects.filter(pk=self.user.pk).update(**fields)
        self.user.refresh_from_db()

    def step(self, action, state, payload, minutes=5):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type=action, state=state, payload=dict(payload),
            expires_at=timezone.now() + timedelta(minutes=minutes))

    def paid(self, name, account="0100000456"):
        from transfers.models import Beneficiary

        return Beneficiary.objects.create(user=self.user, name=name, account_number=account,
                                          bank_name="GTBank", bank_code="058").pk

    def sent_money(self, minutes=1, status=Transaction.SUCCESS):
        Transaction.objects.create(
            user=self.user, service="Transfer to BOLA ADE", amount=Decimal("5000"),
            direction=Transaction.OUT, transaction_status=status, reference="TRF-1",
            meta={"account": ACCOUNT, "bank": "Access Bank"})
        convo = ConversationState.for_msisdn(MSISDN)
        convo.remember_txn("TRF-1")
        ConversationState.objects.filter(pk=convo.pk).update(
            last_txn_at=timezone.now() - timedelta(minutes=minutes))

    def link(self, tier):
        self.step("verification_web", "web_pin", {"tier": tier}, minutes=-5)

    def put(self, state):
        """Bring the chat to `state`; the names are in the table below."""
        now = timezone.now()
        if state != "L":
            ConversationState.objects.create(msisdn=MSISDN, last_verified=now)
        convo = ConversationState.objects.filter(msisdn=MSISDN)
        if state.startswith("U"):
            WhatsAppLink.objects.all().delete()
            if state == "U_FORM":
                WaOnboarding.objects.create(msisdn=MSISDN, step=FLOW_SIGNUP_STATE, payload={},
                                            expires_at=now + timedelta(minutes=20))
            elif state == "U_SIGNIN":
                self.change(phone="0" + MSISDN[3:])
                self.phone.say("i have an account")
                cache.clear()
        elif state == "S":
            self.change(transaction_pin="", bvn_verified=False, nin_verified=False,
                        onboarded_via_whatsapp=True)
            Wallet.objects.filter(user=self.user).update(account_number="")
            signup_web.start(self.user, MSISDN)
        elif state == "P":
            Wallet.objects.filter(user=self.user).update(account_number="")
            WemaProvisioningAttempt.objects.create(
                user=self.user, tracking_id="T-9", identity_type="bvn", identity_hash="h" * 64,
                identity_last4="1234", otp_verified_at=now, expires_at=now + timedelta(minutes=10))
        elif state == "R0":
            self.change(bvn_verified=False, nin_verified=False)
        elif state == "T2P":
            self.change(tier2_review="pending", tier2_review_at=now - timedelta(hours=3))
        elif state == "T2R":
            self.change(tier2_review="rejected", tier2_review_at=now - timedelta(hours=3))
        elif state == "T2L":
            self.link(2)
        elif state == "T3P":
            self.change(tier=2, face_verified=True, tier3_review="pending", tier3_review_at=now,
                        address_verification_pending=True)
        elif state == "T3L":
            self.change(tier=2, face_verified=True)
            self.link(3)
        elif state == "PR":
            self.step("setpin", FLOW_PIN_STATE, {"pin_attempts": 0}, minutes=-20)
        elif state == "TXP":
            self.sent_money(status=Transaction.PENDING)
        elif state in ("SENT", "SENT31"):
            self.sent_money(minutes=31 if state == "SENT31" else 1)
        elif state == "HA":
            convo.update(language="ha")
        elif state == "HUMAN":
            convo.update(status=ConversationState.HUMAN)
        elif state == "INS":
            Wallet.objects.filter(user=self.user).update(balance=Decimal("3500"))
            self.phone.say(f"send 5000 to {ACCOUNT} access")
        elif state == "M":
            self.paid("MENA OBI")
        elif state not in ("T1", "L"):
            self.step(*{
                "C": lambda: ("transfer", FLOW_PIN_STATE, CARD),
                "K": lambda: ("unlock", FLOW_PIN_STATE, {"resume": "balance", "pin_attempts": 0}),
                "F": lambda: ("transfer", FLOW_FORM_STATE, {"pin_attempts": 0}),
                "V": lambda: ("airtime", FLOW_VTU_STATE, {"vtu_kind": "airtime"}),
                "W": lambda: ("transfer", "amount", {"account": ACCOUNT, "bank_code": "044",
                                                     "bank_name": "Access Bank"}),
                "WA": lambda: ("transfer", "account", {"amount": "500"}),
                "WB": lambda: ("transfer", "bank", {"amount": "500", "account": ACCOUNT}),
                "RP": lambda: ("transfer", router.RECIPIENT_STATE, {
                    "amount": "500", "ids": [self.paid("MENA OBI"), self.paid(
                        "YORUBA FASHION", "0100000457")]}),
                "N": lambda: ("beneficiary", router.BENEFICIARY_NAME_STATE,
                              {"id": self.paid("ADA OBI")}),
                "Q": lambda: ("clarify", "answer", {"text": "abeg help", "rounds": 1,
                                                    "question": "What do you need?"}),
                "X": lambda: ("transfer", router.EXECUTING_STATE, CARD),
            }[state]())

    @contextmanager
    def chat(self, state):
        """A chat in `state`, undone afterwards."""
        with transaction.atomic():
            cache.clear()
            self.put(state)
            self.user = User.objects.filter(pk=self.user.pk).first() or self.user
            yield
            transaction.set_rollback(True)
        self.user.refresh_from_db()


#: What the customer sees for each route.
SEES = {
    "own account": "🏦 *Your account number*",
    "menu": "*1.*  💰  Check balance",
    "welcome": "👋 Welcome to *Zitch*",
    "balance": "💰 Your Zitch balance is ₦50,000.00.",
    "history": "transactions*",
    "support": "customer support 24/7: https://wa.me/2340000000000",
    "limits": "📋 You're on *Tier 1*.",
    "how long checks take": "⏳ Your bank does these checks:",
    "plans": "Data bundles",
    "secure now": ("Contact our support team now so they can secure your account.\n\n"
                   "💬 *Zitch help & information*"),
    "pin trouble": "[Reset PIN]",
    "thanks": '👍 Reply "menu" whenever you need anything.',
    "upgrade": "Upgrade to Tier 2",
    "find person": "🔍 I couldn't find anyone called *Ada*",
    "amount asked": "How much would you like to send to",
    "send form": "[Send money]",
    "buy form": "[Buy airtime or data]",
    "form waiting": "or fill the secure *Send money* form above",
    "sign-up form": "[Create account]",
    "form again": "[Continue sign-up]",
    "sign in": "[Sign in]",
    "no account here": "There's no Zitch account on this number yet.",
    "unlock": "Confirm identity",
    "set pin": "[Set PIN]",
    "cancelled": 'Okay, cancelled. Reply "menu" for options.',
    "cannot cancel": "already processing and cannot be cancelled here",
    "opted out": "you're unsubscribed from Zitch promotions",
    "nickname": "⭐ Saved as *",
    # links that ran out
    "page again": "Sorry about that. Tap Continue to open the page again",
    "link closed": "That link is closed. Choose an option below to continue.\n[Create account]",
    "no open link": "There is no open link right now.",
    "face page": "[Verify face]",
    "address page": "[Enter address]",
    "same card": "Send ₦5,000.00 to\nBOLA ADE",
    # what is pending
    "checks": "🪪 *Your verification*",
    "creating": "⏳ *Your account number is still being created.*",
    "tier 2 ongoing": "⏳ *Tier 2 verification is ongoing.*",
    "tier 3 pending": "⏳ *Tier 3 is pending.*",
    "transfer pending": "transfer to BOLA ADE is still processing.",
    "going through": "Your payment is going through",
    # whether the account can be used
    "ready": "✅ *Yes, your account is ready.*",
    "not ready": "⏳ *Not yet.* Your account number is still being created.",
    "receive only": "✅ You can receive money now.\n\nTo send money, verify your identity first.",
    "finish sign-up": "Not yet. Tap Continue to finish signing up.\n[Continue]",
    "account at the end": "Verify your identity to get your account number.",
    # languages
    "hausa": "To, za mu ci gaba da Hausa.",
    "yoruba": "Ó dáa, a ó máa lo Yorùbá.",
    "igbo": "Ọ dị mma, anyị ga-eji Igbo.",
    "pidgin": "Okay, we go dey use Pidgin.",
    "which language": "Which language would you like? Reply *Pidgin*, *Hausa*, *Yoruba* or *Igbo*.",
    "english": "Okay, we'll use English.",
    # small questions
    "never type it": "You're right to be careful. Never type your BVN in this chat.",
    "both numbers": "You need both your BVN and NIN to finish.",
    "lost number": "The bank sends the code to the phone number on your BVN.",
    "pin warning": "⚠️ Please don't type your PIN here. Delete that message.",
    # This customer's address is already proven, so there is nothing to confirm.
    "email": "Your email address",
    "referral": "There is no referral offer I can confirm right now.",
    "connected": "✅ Your Zitch account is already connected here.",
    # a payment that is open
    "waiting": "🔐 Your payment is still waiting.",
    "how to change it": "To change the amount, type it like *3k* or *₦3,000*.",
    "amount again": "Please enter a valid amount",
    "bank again": "I couldn't find that bank.",
    "which one": "Tap an account above",
    "new card 3k": "Send ₦3,000.00 to\nBOLA ADE\nAccess Bank 0123450099",
    "new card 2k": "Send ₦2,000.00 to\nBOLA ADE\nAccess Bank 0123450099",
    "card for Mena": "Send ₦2,000.00 to\nBOLA ADE\nGTBank 0100000456",
    "chosen": "Send ₦500.00 to",
}
#: The routes that may close what is open: asked for in words, or a new card.
CLOSES = {"own account", "menu", "cancelled", "balance", "new card 3k", "send form", "buy form",
          "set pin", "nickname", "chosen"}
#: Read by the assistant first, and by the code when it is off or gave no answer.
ASSISTANT_FIRST = {"model", "amount asked"}
LEFT = "Okay - leaving that"

AZA = ("Mi AZA?", "aza", "my aza", "send aza", "drop aza", "drop my aza abeg", "wetin be my aza",
       "wetin be my acct no", "my acct no", "mi account no", "what's mi account number",
       "my acount number", "gimme my aza", "lambar asusuna", "nomba akanti mi", "nọmba akaụntụ m",
       "my account number", "zitch aza", "My aza abeg?")
MENU = ("Meni", "mene", "memi", "mennu", "menuu", "Menue", "manu", "show me menu")
EXPIRED = ("Link has expired", "the link don expire", "This link don expire.", "e no gree open",
           "page not opening", "showing error", "website unavailable", "send link again")
WHEN = ("Like which time??", "How long again?", "when?", "isn't it ready?", "any update")
READY = ("Can I use the bank now?", "Can I use the bank now for transactions or something else??",
         "is my account ready", "can I transfer now", "Can I transact now?", "how far my account")

CASES = [
    # the customer's own account number
    ("T1", "own account", AZA),
    ("L", "own account", ("Mi AZA?",)),
    ("S", "account at the end", ("my aza", "Mi AZA?")),
    ("U", "welcome", ("my aza", "meni", "can I receive money", "Hello, can I get more info?", "sannu")),
    *((state, "own account", ("Mi AZA?", "wetin be my aza", "my account number"))
      for state in ("C", "K", "F", "V", "W", "WA", "Q")),
    ("X", "going through", ("Mi AZA?", "make it 3k", "how long?")),
    ("HUMAN", "", ("my aza", "Link has expired", "I speak Hausa", "Can I use the bank now?")),
    # not the customer's own account
    ("T1", "find person", ("what is Ada's aza",)),
    ("T1", "amount asked", ("0123456789 gtb", "Send to 0123450099 at Access Bank.")),
    ("T1", "model", ("send 5k to my aza", "Ada aza is 0123456789", "send 2k to Bola aza",
                     "fund my aza", "how much dey my aza")),
    # a link that ran out, or will not open
    ("S", "page again", EXPIRED),
    ("U", "link closed", ("Link has expired", "the link has expired")),
    ("U_SIGNIN", "sign in", ("link expired", "page not opening")),
    ("U_FORM", "form again", ("Link has expired",)),
    ("T2L", "face page", ("The link expire", "e no gree open", "send me another link")),
    ("T2P", "tier 2 ongoing", ("Link has expired",)),
    ("T3L", "address page", ("link don expire",)),
    ("PR", "set pin", ("the link no dey open",)),
    ("P", "creating", ("Link has expired",)),
    ("C", "same card", ("the page no gree open", "e no gree open", "the link is showing error",
                        "Link has expired")),
    ("K", "unlock", ("page not opening",)),
    ("F", "send form", ("Link has expired",)),
    ("V", "buy form", ("Link has expired",)),
    ("T1", "no open link", ("Link has expired", "this link don expire")),
    ("T1", "model", ("my card expired", "my data don expire", "e no gree open")),
    # when, and how it went
    ("P", "creating", WHEN),
    ("T2P", "tier 2 ongoing", (*WHEN, "till when", "how was my verification", "e never ready",
                               "Does that mean my selfie failed?")),
    ("T2R", "face page", ("how long?", "is my tier 2 approved?")),
    # a check asked about by name
    ("T2P", "tier 2 ongoing", ("How is my Tier 2 verification?", "tier 2 status",
                               "is my verification complete", "has my tier 2 been approved",
                               "my tier 2 never complete")),
    ("T3P", "tier 3 pending", ("what about my address verification", "tier 3 still pending")),
    ("P", "creating", ("is my verification complete",)),
    ("S", "finish sign-up", ("is my verification complete", "verification status")),
    ("T1", "checks", ("How is my Tier 2 verification?", "verification status")),
    ("TXP", "checks", ("tier 2 status",)),
    ("C", "waiting", ("is my verification complete",)),
    ("F", "form waiting", ("tier 2 status",)),
    ("T3P", "tier 3 pending", ("how long e go take", "Like which time??")),
    ("TXP", "transfer pending", ("how long?", "Like which time??")),
    ("S", "finish sign-up", ("how long?", "Like which time??", "Does that mean my selfie failed?")),
    ("C", "waiting", ("how long?", "Like which time??")),
    ("F", "form waiting", ("Like which time??",)),      # nothing is pending but the form
    ("F", "ready", ("Can I use the bank now?",)),
    ("T1", "how long checks take", ("how long does tier 2 take",)),
    ("T1", "model", ("Like which time??", "when did I send Ada money")),
    # a command with a letter wrong
    ("T1", "menu", MENU),
    ("T1", "balance", ("balence", "ballance", "balnc")),
    ("T1", "history", ("histroy", "statment")),
    ("T1", "support", ("suport",)),
    ("T1", "set pin", ("rest pin",)),
    ("T1", "send form", ("trasfer", "semd money")),
    ("T1", "buy form", ("airtme",)),
    ("L", "unlock", ("balence", "histroy")),
    ("U", "sign-up form", ("creat account", "create an accouny")),
    *((state, "menu", ("Meni",)) for state in ("W", "WB", "C", "F", "V", "K", "Q")),
    *((state, "cancelled", ("cancle",)) for state in ("W", "WA", "C", "K", "RP", "INS")),
    ("W", "balance", ("balence",)),
    ("WB", "bank again", ("balence",)),
    ("X", "cannot cancel", ("cancle",)),
    ("RP", "chosen", ("mena", "yoruba")),
    ("RP", "which one", ("emeni", "the other account")),
    ("N", "nickname", ("manu", "meni")),
    ("M", "card for Mena", ("send 2k to Mena",)),
    ("T1", "opted out", ("stop",)),
    ("T1", "model", ("mango", "money", "sop", "Bolanle", "transfered", "yes that one")),
    # can the account be used
    ("T1", "ready", (*READY, "can I receive money", "my account don ready?")),
    ("P", "not ready", READY),
    ("R0", "receive only", ("can I receive money", "Can I use the bank now?")),
    ("S", "finish sign-up", ("Can I use the bank now?", "Can I transact now?")),
    ("T1", "limits", ("how much can I send",)),
    ("T1", "model", ("can I send 50k today", "can I use my card", "can i send to opay",
                     "can i use my sister's account", "can i transfer without verification",
                     "i can't use my account")),
    # languages
    ("T1", "hausa", ("I speak Hausa", "ina jin hausa", "hausa")),
    ("T1", "yoruba", ("speak yoruba", "mo gbo yoruba")),
    ("T1", "igbo", ("asụsụ igbo", "igbo")),
    ("T1", "pidgin", ("abeg yarn pidgin",)),
    ("T1", "which language", ("i no sabi english",)),
    *((state, "hausa", ("I speak Hausa.",))
      for state in ("U", "U_SIGNIN", "U_FORM", "S", "P", "T2P", "C", "F", "V", "W", "RP", "Q")),
    ("HA", "english", ("English",)),
    ("W", "amount again", ("hausa",)),
    ("T1", "model", ("send 2k to Hausa Stores",)),
    ("T1", "menu", ("sannu", "ina kwana", "bawo ni", "e kaaro", "kedu", "how far")),
    # the amount again, for the same person
    ("INS", "new card 3k", ("3k", "try 3k instead", "make it 3k", "Try 3,000 instead.")),
    ("INS", "amount again", ("yes",)),
    ("INS", "menu", ("Meni",)),
    ("C", "new card 3k", ("make it 3k", "₦3,000")),
    ("C", "how to change it", ("make it 3000", "make it three thousand")),
    ("C", "waiting", ("123", "it is 1234", "sannu", "good morning")),
    ("C", "pin warning", ("5000", "482915")),
    ("SENT", "new card 2k", ("send 2k to the same person",)),
    ("SENT31", "model", ("send 2k to the same person",)),
    # small questions, and an account they already have
    ("S", "never type it", ("I can't give you my BVN", "I no want send BVN for chat.")),
    ("S", "both numbers", ("Can it be only nin", "Can I use just NIN?")),
    ("S", "lost number", ("I don't have the number to verify my bvn",
                          "I lost access to my old number.")),
    ("S", "pin warning", ("I typed my details and PIN here. What now?",)),
    ("S", "connected", ("I already have an account.",)),
    ("S", "referral", ("Any referral bonus?",)),
    ("U", "no account here", ("I already have an account.",)),
    ("U", "both numbers", ("Can I use just NIN?",)),
    ("T1", "connected", ("i have an account",)),
    ("T1", "pin warning", ("I typed my details and PIN here. What now?",)),
    ("T1", "email", ("How do I confirm my email?",)),
    ("T1", "referral", ("Any referral bonus?",)),
    ("T1", "plans", ("Which plans can I buy then?",)),
    # short requests with one fixed answer
    ("T1", "support", ("talk to a person", "agent please", "Customer care number",
                       "I want to complain", "abeg I wan talk to a human")),
    ("C", "waiting", ("thanks o", "Thank you so much")),
    *((state, "secure now", ("Someone hacked my account",)) for state in ("C", "F", "V", "W", "Q")),
    ("T1", "secure now", ("my phone was stolen", "Someone hacked my account", "block my account",
                          "fraud", "abeg block my account")),
    ("T1", "pin trouble", ("my pin no dey work",)),
    ("T1", "thanks", ("Thank you so much", "thanks o", "God bless you", "nagode", "daalụ")),
    ("T1", "upgrade", ("verify my identity", "upgrade to tier 2", "I want to upgrade")),
    ("U", "sign-up form", ("abeg I wan open account",)),
    # not one of them
    ("T1", "model", ("send 5k to the agent", "block Ada's account", "thank you Ada",
                     "my phone was stolen send 5k to Bola", "upgrade my phone",
                     "verify 0123456789")),
    ("T1", "model", ("I was debited but the page showed error", "the site debit me and e dey show error",
                     "I closed the page, did the 5k go?", "please send my WAEC pin to this chat",
                     "you sent me the wrong pin here")),
]
#: Heard in a voice note: a word misheard must never cost somebody their payment.
HEARD = ("Meni.", "Manny", "Men you", "Mennu", "Kancel", "Council", "Bye", "Okay.", "Yes", "Hello",
         "Hello.", "Hi", "Start", "How long?", "Balans", "Any update?", "Thank you.", "One", "Three K",
         "Make it three thousand.", "I speak Hausa", "Hmm", "You", "Good morning.")
#: The eighteen evaluation cases, by the rows that cover them.
EVALUATION = {
    "E01": ("S", "I typed my details and PIN here. What now?"),
    "E02": ("S", "I no want send BVN for chat."),
    "E03": ("T2P", "Does that mean my selfie failed?"),
    "E04": ("P", "How long again?"),
    "E05": ("P", "Can I transact now?"),
    "E06": ("U", "I already have an account."),
    "E07": ("S", "This link don expire."),
    "E08": ("T1", "How do I confirm my email?"),
    "E09": ("S", "I speak Hausa."),
    "E10": ("T1", "My aza abeg?"),
    "E11": ("INS", "Meni"),
    "E12": ("T1", "Send to 0123450099 at Access Bank."),
    "E13": ("INS", "Try 3,000 instead."),
    "E14": ("T1", "Which plans can I buy then?"),
    "E15": ("S", "Any referral bonus?"),
    "E16": ("S", "Can I use just NIN?"),
    "E17": ("U", "Hello, can I get more info?"),
    "E18": ("S", "I lost access to my old number."),
}
SORRY = "Sorry, I didn't get that."
ASKS = {"name": "clarify", "input": {"reason": "Which one do you mean?"}}


class RouteTests(ConversationCase):

    def rows(self):
        return [(state, route, text) for state, route, texts in CASES for text in texts]

    def open_step(self):
        return PendingAction.objects.exclude(
            action_type__in=("signup_web", "verification_web")).order_by("-pk").first()

    def check(self, state, route, text, *, voice=False, model=None):
        step = self.open_step()
        moved = Transaction.objects.count()
        got = self.phone.say(text, voice=voice)
        seen = Phone.read(got)
        if model and route in ASSISTANT_FIRST:
            self.assertIn("Which one do you mean?", seen)
        elif route == "model":
            self.assertIn(SORRY, seen)
        elif route:
            self.assertIn(SEES[route], seen)
            self.assertNotIn(SORRY, seen)
        else:
            self.assertEqual(got, [])
        if model:
            self.assertEqual(model.called, route in ASSISTANT_FIRST, "who read it")
        self.assertEqual(Transaction.objects.count(), moved)
        if state == "S":
            self.assertNotIn("Tier", seen)
        if step and route not in CLOSES:
            self.assertTrue(PendingAction.objects.filter(pk=step.pk).exists(), "the step was lost")
        if route.startswith("new card"):
            card = PendingAction.objects.get(action_type="transfer")
            self.assertEqual((card.state, card.payload["account"]), (FLOW_PIN_STATE, ACCOUNT))
        if state in KEEPS and route in ("own account", "menu") and state != "X":
            self.assertIn(LEFT, seen)       # never dropped without a word

    def test_the_table_is_big_enough_and_repeats_nothing(self):
        rows = self.rows()
        self.assertGreaterEqual(len(rows), 150)
        self.assertEqual(len(rows), len({(state, text) for state, _route, text in rows}))

    def test_the_evaluation_cases_are_all_in_it(self):
        rows = {(state, text) for state, _route, text in self.rows()}
        self.assertEqual(len(EVALUATION), 18)
        self.assertEqual([k for k, row in EVALUATION.items() if row not in rows], [])

    def test_with_the_assistant_off(self):
        for state, route, text in self.rows():
            with self.subTest(state=state, text=text, route=route), self.chat(state):
                self.check(state, route, text)

    def test_with_the_assistant_on_a_fixed_answer_never_waits_for_it(self):
        SystemSetting.set("ai_enabled_global", "1")
        WhatsAppLink.objects.update(ai_enabled=True)
        self.enterContext(patch("whatsapp.ai.llm_available", return_value=True))
        for state, route, text in self.rows():
            with self.subTest(state=state, text=text, route=route), self.chat(state), \
                    patch("whatsapp.llm.call_tools", return_value=ASKS) as model:
                self.check(state, route, text, model=model)

    def test_a_word_misheard_never_drops_an_open_payment(self):
        for state in ("C", "F", "V", "W", "WA", "WB", "RP", "INS", "X"):
            for text in HEARD:
                with self.subTest(state=state, heard=text), self.chat(state):
                    step = self.open_step()
                    self.assertTrue(self.phone.say(text, voice=True))
                    kept = PendingAction.objects.get(pk=step.pk)
                    self.assertEqual((kept.state, kept.payload.get("amount")),
                                     (step.state, step.payload.get("amount")))
                    self.assertEqual(PendingAction.objects.filter(action_type="transfer").count(),
                                     0 if state == "V" else 1)

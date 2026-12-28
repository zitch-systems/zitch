"""Tapping "I have an account": every answer has a next step (28 Dec 2026).

The minute's wait between codes was taken before the account was looked up, so a
number with no account that tapped twice was told to wait for a code nobody had
sent. "Create account" sends a number that already has an account to sign-in, so
sign-in must never answer such a number with "Create account".
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User

from . import flows, login_flow, router
from .flows import handle_flow_request
from .login_flow import CODE_STATE, PIN_STATE, _token
from .models import WaOnboarding, WhatsAppLink
from .pin_words import PIN_IN_CHAT, PIN_OR_CODE_IN_CHAT
from .test_flow_e2e import FlowContractMixin

MSISDN = "2348099990011"
LOCAL = "08099990011"
TWO_PAGES = {"RESULT_SCREEN": True}
ONE_PAGE = {"RESULT_SCREEN": True, "LOGIN_ONE_SCREEN": True}
WAIT = "Please wait a moment, then try again."


@override_settings(WHATSAPP_FLOW=TWO_PAGES, ZITCH_LINKS={"SUPPORT_EMAIL": "help@zitch.test"})
class SignInEntryBase(FlowContractMixin, TestCase):

    def setUp(self):
        cache.clear()
        self.texts, self.buttons, self.cards, self.sms = [], [], [], []
        self.card_ok = self.sms_ok = True
        self.enterContext(patch("requests.sessions.Session.request",
                                side_effect=AssertionError("Unexpected network call")))
        self.enterContext(patch("whatsapp.providers.flows_live", return_value=True))
        self.enterContext(patch("whatsapp.providers.send_flow", side_effect=self._card))
        self.enterContext(patch("utility.providers.send_sms", side_effect=self._sms))
        self.enterContext(patch("whatsapp.router.reply",
                                side_effect=lambda m, text, *a, **k: self.texts.append(text)))
        self.enterContext(patch(
            "whatsapp.router.reply_buttons",
            side_effect=lambda m, body, buttons, **k: self.buttons.append((body, buttons, k))))

    def _card(self, msisdn, token, **kw):
        self.cards.append({"token": token, **kw})
        return {"success": self.card_ok}

    def _sms(self, phone, text, **kw):
        self.sms.append({"phone": phone, "text": text, **kw})
        return {"success": self.sms_ok}

    def account(self, phone=LOCAL, **kw):
        return User.objects.create_user(**{
            "username": phone, "phone": phone, "phone_verified": True,
            "transaction_pin": make_password("638291"), **kw})

    def say(self, text):
        """Everything sent in answer to one message."""
        for seen in (self.texts, self.buttons, self.cards, self.sms):
            seen.clear()
        router.handle_inbound(MSISDN, text)

    def code(self):
        return self.sms[-1]["text"].split("code is ")[1][:6]

    def exchange(self, data=None, action="data_exchange"):
        return handle_flow_request({"action": action, "data": data or {},
                                    "flow_token": _token(WaOnboarding.objects.get())})


class NoAccountTests(SignInEntryBase):

    def test_no_account_offers_create_account_and_takes_no_lock(self):
        for _ in range(2):      # the second tap gets the same answer, not a wait
            self.say("i have an account")
            [(body, buttons, extra)] = self.buttons
            self.assertEqual(body, "There's no Zitch account on this number yet. Tap *Create account* "
                                   "to open one.\n\nIf you opened Zitch with another number, message "
                                   "us from that number.")
            self.assertEqual(buttons, [("create account", "Create account")])
            self.assertIn("Reply *1* to open one", extra["fallback"])
            self.assertEqual((self.texts, self.cards, self.sms), ([], [], []))

    def test_with_sign_up_off_it_is_not_offered(self):
        with patch("whatsapp.router._chat_signup_allowed", return_value=False):
            self.say("i have an account")
        self.assertEqual(self.buttons, [])
        self.assertEqual(self.texts, [router.UNLINKED_SIGNUP_UNAVAILABLE])

    def test_an_account_that_cannot_sign_in_goes_to_support_and_never_loops(self):
        for made in ({"is_active": False}, {"phone_verified": False}, {"transaction_pin": ""}):
            for phone in (LOCAL, MSISDN, "+" + MSISDN):
                for said in ("i have an account", "create account"):
                    with self.subTest(made=made, phone=phone, said=said):
                        User.objects.all().delete()
                        self.account(phone, **made)
                        self.say(said)
                        self.assertEqual(self.texts, [
                            "We found your Zitch account, but it can't sign in here yet. Our support "
                            "team will help you finish.\n\nEmail support: help@zitch.test"])
                        self.assertEqual((self.buttons, self.cards, self.sms), ([], [], []))
                        self.assertFalse(WaOnboarding.objects.exists())

    def test_a_pin_that_needs_a_reset_goes_to_support(self):
        self.account(pin_reset_required=True)
        self.say("i have an account")
        self.assertEqual(self.texts, ["Your PIN needs a reset before you can sign in. Our support "
                                      "team will help you.\n\nEmail support: help@zitch.test"])
        self.assertEqual(self.sms, [])

    def test_the_account_that_can_sign_in_wins_over_an_older_one_that_cannot(self):
        self.account(MSISDN, is_active=False)
        self.account("+" + MSISDN, transaction_pin="")
        good = self.account()
        self.say("i have an account")
        self.assertEqual(len(self.cards), 1)
        self.assertEqual(WaOnboarding.objects.get().payload["user_id"], good.pk)


class ResendTests(SignInEntryBase):

    def setUp(self):
        super().setUp()
        self.user = self.account()

    def open(self):
        self.say("i have an account")
        self.first = self.cards[-1]
        self.sent_code = self.code()

    def test_the_sms_is_given_the_time_limit_of_a_form(self):
        self.open()
        self.assertEqual(self.sms[0]["timeout"], router.FLOW_SEND_TIMEOUT)

    def test_tapping_again_brings_the_form_back_without_a_new_code(self):
        self.open()
        until = WaOnboarding.objects.get().expires_at
        for said in ("i have an account", "2", "proceed"):
            with self.subTest(said=said):
                cache.clear()
                self.say(said)
                [card] = self.cards
                self.assertEqual(card, self.first)      # same token, same words
                self.assertEqual((self.sms, self.texts, self.buttons), ([], [], []))
        self.assertEqual(WaOnboarding.objects.get().expires_at, until)
        self.assertEqual(self.exchange({"number": self.sent_code})["screen"], flows.PIN_CHAIN)

    def test_a_code_typed_in_the_chat_brings_the_form_back_once(self):
        self.open()
        for said in (self.sent_code, "my code is " + self.sent_code, "638291"):
            with self.subTest(said=said):
                cache.clear()
                self.say(said)
                [card] = self.cards
                self.assertEqual(card["body"], f"{PIN_OR_CODE_IN_CHAT}\n\n{self.first['body']}")
                self.assertEqual((card["token"], card["cta"]), (self.first["token"], "Sign in"))
                self.assertEqual((self.sms, self.texts), ([], []))
                self.say(said)
                self.assertEqual(self.texts,
                                 [PIN_OR_CODE_IN_CHAT + "\n\nTap *Sign in* on the card above."])
                self.assertEqual(self.cards, [])
        self.assertFalse(WhatsAppLink.objects.exists())

    def test_with_the_code_done_only_the_pin_is_spoken_of(self):
        self.open()
        self.exchange({"number": self.sent_code})
        self.say("638291")
        self.assertEqual(self.cards[0]["body"],
                         PIN_IN_CHAT + "\n\nEnter your PIN to connect this WhatsApp.")
        cache.clear()
        self.say("no code")     # nothing to send again: the code is already done
        self.assertEqual((len(self.cards), self.sms), (1, []))

    def test_other_words_say_which_button_and_send_it(self):
        self.open()
        self.say("what is this")
        [card] = self.cards
        self.assertEqual(card["body"], "Tap *Sign in* below to enter your code and PIN. "
                                       "Reply *cancel* to stop.")
        self.assertEqual((card["token"], self.texts), (self.first["token"], []))
        self.say("hello")
        self.assertEqual(self.cards, [])
        self.assertEqual(self.texts, ["Tap *Sign in* on the card above to enter your code and PIN. "
                                      "Reply *cancel* to stop."])

    def test_no_code_arrived_gets_a_new_one_after_a_minute(self):
        self.open()
        self.say("I didn't get the code")
        [(body, buttons, _)] = self.buttons
        self.assertEqual(body, "Your sign-in code was just sent. Please try again in a minute.")
        self.assertEqual(buttons, [("resend", "Try again")])
        self.assertEqual(self.sms, [])
        cache.clear()           # the minute is over
        self.say("resend")
        self.assertEqual((len(self.sms), len(self.cards)), (1, 1))
        self.assertNotEqual(self.cards[0]["token"], self.first["token"])
        self.assertEqual(self.exchange({"number": self.code()})["screen"], flows.PIN_CHAIN)

    def test_straight_after_a_cancel_try_again_is_a_button(self):
        # The code that was sent went with the sign-in, so none is spoken of.
        self.open()
        self.say("cancel")
        self.say("i have an account")
        [(body, buttons, extra)] = self.buttons
        self.assertEqual(body, WAIT)
        self.assertEqual(buttons, [("i have an account", "Try again")])
        self.assertIn("Reply *2*", extra["fallback"])

    def test_a_code_that_could_not_be_sent_can_be_tried_again_soon(self):
        self.sms_ok = False
        with patch.object(login_flow.cache, "set", wraps=cache.set) as shorten:
            self.say("i have an account")
        [(body, buttons, _)] = self.buttons
        self.assertEqual(body, "We couldn't send your sign-in code. Please try again.")
        self.assertEqual(buttons, [("i have an account", "Try again")])
        self.assertFalse(WaOnboarding.objects.exists())
        self.assertEqual(shorten.call_args.args[2], 10)

    def test_a_code_is_said_to_be_sent_only_while_one_works(self):
        self.sms_ok = False
        self.say("i have an account")       # nothing went out
        self.say("i have an account")
        self.assertEqual([body for body, *_ in self.buttons], [WAIT])
        self.assertEqual(self.buttons[0][1], [("i have an account", "Try again")])
        self.sms_ok = True
        cache.clear()
        self.open()
        for wrong in range(2):              # the second wrong code ends the sign-in
            self.exchange({"number": "000000" if self.sent_code != "000000" else "111111"})
        self.assertFalse(WaOnboarding.objects.exists())
        self.say("i have an account")
        self.assertEqual([body for body, *_ in self.buttons], [WAIT])
        cache.clear()
        self.open()
        WaOnboarding.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.say("i have an account")
        self.assertEqual([body for body, *_ in self.buttons], [WAIT])

    def test_a_form_that_did_not_open_keeps_its_code(self):
        self.card_ok = False
        self.say("i have an account")
        sent = self.code()
        [(body, buttons, _)] = self.buttons
        self.assertEqual(body, "The sign-in form didn't open. Please try again.")
        self.assertEqual(buttons, [("i have an account", "Try again")])
        self.card_ok = True
        self.say("i have an account")
        self.assertEqual((len(self.cards), self.sms, self.buttons), (1, [], []))
        self.assertEqual(self.exchange({"number": sent})["screen"], flows.PIN_CHAIN)

    def test_a_card_that_did_not_go_is_not_pointed_at(self):
        self.open()
        self.card_ok = False
        self.say("what is this")
        self.assertEqual(self.buttons[0][0], "The sign-in form didn't open. Please try again.")
        self.card_ok = True
        self.say("what is this")
        self.assertEqual((len(self.cards), self.texts), (1, []))

    def test_a_warning_is_kept_when_the_form_does_not_open(self):
        self.open()
        self.card_ok = False
        self.say("638291")
        self.assertEqual(self.buttons[0][0], PIN_OR_CODE_IN_CHAT
                         + "\n\nThe sign-in form didn't open. Please try again.")


class ReopenedFormTests(SignInEntryBase):
    """WhatsApp opens a form only on a page no other page leads to."""

    def setUp(self):
        super().setUp()
        self.account()

    def test_the_two_page_form(self):
        self.say("i have an account")
        code = self.code()
        self.exchange({"number": "000000" if code != "000000" else "000001"})
        page = self.exchange(action="INIT")
        self.assertScreen(page)
        self.assertEqual(page["screen"], flows.CODE_SCREEN)
        self.exchange({"number": code})
        self.assertEqual(WaOnboarding.objects.get().step, PIN_STATE)
        page = self.exchange(action="INIT")
        self.assertScreen(page)
        self.assertEqual(page["screen"], flows.PIN_SCREEN)
        page = self.exchange({"pin": "111111"})
        self.assertScreen(page, standing_on=flows.PIN_SCREEN)
        page = self.exchange(action="INIT")
        self.assertEqual(page["screen"], flows.PIN_SCREEN)
        done = self.exchange({"pin": "638291"})
        self.assertScreen(done, standing_on=flows.PIN_SCREEN)
        self.assertTrue(WhatsAppLink.objects.filter(status="active").exists())

    @override_settings(WHATSAPP_FLOW=ONE_PAGE)
    def test_the_one_page_form(self):
        self.say("i have an account")
        self.exchange({"number": self.code(), "pin": "111111"})
        page = self.exchange(action="INIT")
        self.assertScreen(page)
        self.assertEqual(page["screen"], flows.PIN_SCREEN)
        self.exchange({"pin": "638291"})
        self.assertTrue(WhatsAppLink.objects.filter(status="active").exists())


class OtherRowsTests(SignInEntryBase):

    def test_an_expired_sign_in_starts_a_new_one(self):
        self.account()
        self.say("i have an account")
        WaOnboarding.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        cache.clear()
        self.say("i have an account")
        self.assertEqual((len(self.sms), len(self.cards)), (1, 1))
        self.assertEqual(WaOnboarding.objects.get().step, CODE_STATE)

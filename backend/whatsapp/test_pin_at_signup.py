"""The 6-digit PIN is chosen with the SMS code, in place of an app password
(26 Dec 2026). It is held as a hash and starts working when the identity page
is finished, so an account with no working PIN still means "sign-up unfinished".
"""
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from accounts.models import User

from . import flows, router, signup_web
from .models import PendingAction, WaOnboarding
from .signup_web import DONE
from .test_flow_e2e import FlowContractMixin
from .test_release4 import SIGNUP_ON
from .test_signup_reopen import FLAGS, NEW_MSISDN, _call, _ob
from .test_signup_web import ADDRESS, GOOD_PIN, MSISDN, _LinkBase

LINK = {**SIGNUP_ON, "SIGNUP_LINK": True}
ROW = {"flow_screen": flows.VERIFY_PASSWORD}


def _at_code(**extra):
    return _ob(flows.FLOW_VERIFY_PW_STATE, **ROW, phone_code_hash=make_password("123456"),
               phone_code_attempts=0,
               phone_code_exp=(timezone.now() + timedelta(minutes=10)).isoformat(), **extra)


def _submit(ob, pin=GOOD_PIN, again=None, code="123456"):
    return _call(ob, "data_exchange", flows.VERIFY_PASSWORD,
                 {"phone_code": code, "pin": pin, "confirm_pin": pin if again is None else again})


class FormPageTests(SimpleTestCase):

    def test_both_code_pages_ask_for_a_pin_and_no_password(self):
        path = Path(flows.__file__).parent / "flow_assets" / "pin_flow.json"
        pages = {s["id"]: s for s in json.loads(path.read_text())["screens"]}
        for name in (flows.VERIFY_PASSWORD, flows.VERIFY_RESUME):
            with self.subTest(page=name):
                form = next(c for c in pages[name]["layout"]["children"] if c["type"] == "Form")
                inputs = {c["name"]: c for c in form["children"] if c["type"] == "TextInput"}
                self.assertEqual(list(inputs), ["phone_code", "pin", "confirm_pin"])
                for box in ("pin", "confirm_pin"):
                    self.assertEqual(inputs[box]["input-type"], "passcode")
                    self.assertEqual((inputs[box]["min-chars"], inputs[box]["max-chars"]), (6, 6))
                sent = form["children"][-1]["on-click-action"]["payload"]
                self.assertEqual(set(sent), {"phone_code", "pin", "confirm_pin"})


class CodePageTests(FlowContractMixin, TestCase):

    def setUp(self):
        cache.clear()
        self.reply = self.enterContext(patch("whatsapp.router.reply"))

    @override_settings(WHATSAPP_FLOW=FLAGS)
    def test_a_refused_pin_says_why_and_costs_no_code_attempt(self):
        ob = _at_code()
        for pin, again, why in (("123456", None, "too easy to guess"),
                                ("000000", None, "too easy to guess"),
                                ("48291", None, "6 digits"),
                                ("", None, "6 digits"),
                                (GOOD_PIN, "482916", "match")):
            with self.subTest(pin=pin):
                page = _submit(ob, pin, again)
                self.assertEqual(page["screen"], flows.VERIFY_PASSWORD)
                self.assertIn(why, page["data"]["error_message"])
        ob.refresh_from_db()
        self.assertFalse(ob.payload.get("phone_code_attempts"))
        self.assertNotIn("signup_pin_hash", ob.payload)

    @override_settings(WHATSAPP_FLOW=LINK)
    def test_the_account_opens_with_the_pin_held_and_not_working_yet(self):
        ob = _at_code()
        with patch("whatsapp.signup_web.hand_over", return_value=True):
            page = _submit(ob)
        self.assertScreen(page, standing_on=flows.VERIFY_PASSWORD)
        user = User.objects.get(phone="08077770009")
        self.assertEqual(user.transaction_pin, "")
        self.assertTrue(check_password(GOOD_PIN, user.signup_pin))
        self.assertNotIn(GOOD_PIN, user.signup_pin)
        self.assertFalse(user.has_usable_password())
        self.assertTrue(user.phone_verified)

    @override_settings(WHATSAPP_FLOW=LINK)
    def test_a_form_opened_before_the_change_still_takes_a_password(self):
        ob = _at_code()
        with patch("whatsapp.signup_web.hand_over", return_value=True):
            _call(ob, "data_exchange", flows.VERIFY_PASSWORD,
                  {"phone_code": "123456", "password": "Sunny-day-42",
                   "confirm_password": "Sunny-day-42"})
        user = User.objects.get(phone="08077770009")
        self.assertTrue(user.check_password("Sunny-day-42"))
        self.assertEqual(user.signup_pin, "")

    @override_settings(WHATSAPP_FLOW=FLAGS)
    def test_with_no_identity_step_sign_up_finishes_there(self):
        ob = _at_code()
        with patch("whatsapp.router._start_add_account"):
            page = _submit(ob)
        self.assertScreen(page, standing_on=flows.VERIFY_PASSWORD)
        user = User.objects.get(phone="08077770009")
        self.assertTrue(user.check_transaction_pin(GOOD_PIN))
        self.assertEqual(user.signup_pin, "")
        self.assertFalse(WaOnboarding.objects.filter(msisdn=NEW_MSISDN).exists())

    @override_settings(WHATSAPP_FLOW=SIGNUP_ON)
    def test_the_forms_own_pages_finish_at_the_address(self):
        ob = _at_code()
        with patch("whatsapp.release4._bank_ready", return_value=False), \
                patch("whatsapp.release4.send_signup_welcome") as welcome:
            page = _submit(ob)
            self.assertEqual(page["screen"], flows.SIGNUP_ADDRESS)
            ob.refresh_from_db()
            done = _call(ob, "data_exchange", flows.SIGNUP_ADDRESS,
                         {"house_number": "12", "street": "Allen Avenue", "state": "Lagos",
                          "lga": "Ikeja"})
        self.assertScreen(done, standing_on=flows.SIGNUP_ADDRESS)
        self.assertIn(done["screen"], (flows.RESULT_SCREEN, flows.SUCCESS_SCREEN))
        user = User.objects.get(phone="08077770009")
        self.assertTrue(user.check_transaction_pin(GOOD_PIN))
        welcome.assert_called_once()

    def test_the_checklist_shows_one_pin_and_no_password(self):
        card = router._signup_status_lines(_at_code())
        self.assertIn("⬜ 6-digit PIN", card)
        self.assertNotIn("password", card.lower())


class IdentityPageTests(_LinkBase):

    def setUp(self):
        super().setUp()
        self.user.signup_pin = make_password(GOOD_PIN)
        self.user.save()

    def _ready(self):
        self.verified()
        pa = self.action()
        pa.payload["t2"] = "pending"
        pa.save(update_fields=["payload"])

    def test_the_address_finishes_sign_up_and_the_pin_starts_working(self):
        self._ready()
        self.assertTrue(self.state(self.tap())["pin_chosen"])
        body = self.post("address", **ADDRESS).json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["state"]["stage"], "done")
        self.assertEqual(body["first_name"], "Ngozi")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_transaction_pin(GOOD_PIN))
        self.assertEqual(self.user.signup_pin, "")
        self.assertEqual(self.action().state, DONE)
        self.tier3.assert_called_once()
        self.welcome.assert_called_once()
        self.assertIn("Welcome to Zitch", self.tap().content.decode())

    def test_an_address_that_is_refused_finishes_nothing(self):
        self._ready()
        self.assertFalse(self.post("address", **{**ADDRESS, "street": ""}).json()["ok"])
        self.user.refresh_from_db()
        self.assertEqual(self.user.transaction_pin, "")
        self.assertTrue(self.user.signup_pin)

    def test_it_also_finishes_in_a_browser_given_its_cookie_by_that_step(self):
        self._ready()
        self.tap()
        del self.browser.cookies[f"__Secure-zs_{self.action().pk}"]
        self.assertEqual(self.post("address", **ADDRESS).json()["state"]["stage"], "done")
        self.assertIn("Welcome to Zitch", self.tap().content.decode())

    def test_someone_who_chose_no_pin_is_still_asked_for_one(self):
        User.objects.filter(pk=self.user.pk).update(signup_pin="")
        self._ready()
        self.assertEqual(self.post("address", **ADDRESS).json()["state"]["stage"], "pin")

    def test_the_messages_do_not_ask_for_a_pin_already_chosen(self):
        signup_web.hand_over(self.user, MSISDN)
        signup_web.follow_up_after_form(MSISDN)
        sent = [str(c) for c in (*self.cta.call_args_list, *self.reply.call_args_list)]
        self.assertEqual(len(sent), 2)
        for text in sent:
            self.assertNotIn("create your PIN", text)
            self.assertNotIn("password", text)
        self.assertIn("✓ PIN created", str(self.cta.call_args_list[0]))
        self.assertEqual(self.cta.call_args[0][1],
                         "Tap Continue to finish setting up your account.")

    def test_after_the_bvn_every_way_of_finishing_sends_the_link_again(self):
        self.verified()
        self.user.refresh_from_db()
        for word in ("continue", "8", "set pin", "verify"):
            with self.subTest(word=word):
                self.assertTrue(signup_web.chat_wants_link(self.user, MSISDN, word))

    def test_the_account_number_message_says_how_to_finish(self):
        from wallet import notices

        self.assertIn("continue", notices.pin_step_text(self.user))
        self.user.signup_pin = ""
        self.assertEqual(notices.pin_step_text(self.user), notices.PIN_STEP_TEXT)

    def test_a_new_link_days_later_still_has_the_pin(self):
        PendingAction.objects.all().update(created=timezone.now() - timedelta(days=5),
                                           expires_at=timezone.now() - timedelta(days=5))
        self.path = urlsplit(signup_web.start(self.user, MSISDN)).path
        self.assertTrue(self.state(self.tap())["pin_chosen"])

    # --- 26 Dec 2026: the chat of a customer who left before verifying ---------- #
    def say(self, text):
        from .router import handle_inbound

        self.cta.reset_mock()
        self.reply.reset_mock()
        with patch("whatsapp.router.send_menu"):
            handle_inbound(MSISDN, text)
        return " ".join(str(c.args[1]) for c in self.reply.call_args_list)

    def test_account_number_and_send_money_answer_with_the_button(self):
        # The customer replied 7, was told to "set" the PIN they already had, then
        # replied 2 and was told to reply 8. Each now gets the button at once.
        for text, says in (("7", "account number"), ("account details", "account number"),
                           ("2", "send money"), ("send money", "send money")):
            with self.subTest(text=text):
                self.assertEqual(self.say(text), "")
                self.cta.assert_called_once()
                self.assertIn(says, self.cta.call_args.args[1])
                self.assertEqual(self.cta.call_args.kwargs["cta"], "Continue")

    @override_settings(WA_REAUTH_IDLE_MINUTES=15)
    def test_nobody_is_told_to_set_the_pin_they_already_chose(self):
        for text in ("7", "1", "9", "482915"):
            with self.subTest(text=text):
                said = self.say(text) + str(self.cta.call_args)
                self.cta.assert_called_once()
                self.assertNotIn("set pin", said.lower())
                self.assertNotIn("Set your 6-digit", said)

    def test_a_pin_typed_in_the_chat_is_to_be_deleted_and_the_button_follows(self):
        said = self.say(GOOD_PIN)
        self.cta.assert_called_once()
        body = self.cta.call_args.args[1]
        self.assertEqual(said, "")
        self.assertIn("Delete that message", body)
        self.assertIn("starts working", body)
        self.assertNotIn(GOOD_PIN, body)

    def test_the_button_reopens_the_page_already_open_instead_of_closing_it(self):
        self.tap()
        self.post("bvn", bvn="123")                 # this browser holds the link
        before = self.action()
        self.say("7")
        self.assertEqual(urlsplit(self.cta.call_args.args[2]).path, self.path)
        self.assertEqual(self.action().pk, before.pk)
        self.assertEqual(self.state(self.tap())["pin_chosen"], True)
        self.assertRegex(self.cta.call_args.kwargs["footer"], r"^The link expires in \d+ minutes$")

    def test_a_link_about_to_end_is_replaced(self):
        PendingAction.objects.filter(pk=self.action().pk).update(
            expires_at=timezone.now() + timedelta(minutes=5))
        self.say("7")
        self.assertNotEqual(urlsplit(self.cta.call_args.args[2]).path, self.path)
        self.assertEqual(self.cta.call_args.kwargs["footer"], "The link expires in 30 minutes")

    @override_settings(WA_REAUTH_IDLE_MINUTES=15)
    def test_an_account_number_already_issued_is_shown_with_the_button(self):
        self.verified()
        with patch("whatsapp.router._send_account_details") as details:
            self.assertNotIn("set pin", self.say("7"))
        details.assert_called_once()
        self.cta.assert_called_once()

    def test_a_button_that_cannot_be_sent_falls_back_to_the_words(self):
        self.cta.return_value = {"success": False}
        self.assertIn("reply *8*", self.say("2"))
        self.assertIn("Delete that message", self.say(GOOD_PIN))

    def test_a_row_tapped_on_an_expired_list_is_not_a_menu_number(self):
        self.cta.reset_mock()
        router.handle_inbound(MSISDN, "2", list_reply=True)
        self.cta.assert_not_called()
        self.assertIn("list has expired", self.reply.call_args.args[1])

    def test_someone_with_a_working_pin_gets_the_ordinary_answers(self):
        self.user.set_transaction_pin(GOOD_PIN)
        self.user.save()
        for text in ("7", "2", "123456"):
            self.say(text)
            self.cta.assert_not_called()


class AccountTests(TestCase):

    def test_setting_a_pin_anywhere_drops_the_one_held_from_sign_up(self):
        user = User.objects.create(username="p", phone="08000000001",
                                   signup_pin=make_password(GOOD_PIN))
        user.set_transaction_pin("739154")
        user.save(update_fields=list(User.PIN_UPDATE_FIELDS))
        user.refresh_from_db()
        self.assertEqual(user.signup_pin, "")
        self.assertFalse(user.use_signup_pin())
        self.assertTrue(user.check_transaction_pin("739154"))

    def test_the_held_pin_cannot_pay(self):
        from common.http import evaluate_transaction_pin

        user = User.objects.create(username="q", phone="08000000002",
                                   signup_pin=make_password(GOOD_PIN))
        self.assertFalse(evaluate_transaction_pin(user, GOOD_PIN)[0])

"""Customer-journey fixes from the December 2026 audit.

Each class is one thing a customer saw that was wrong:

- typing beside an open PIN reset (or identity check) was answered as if a
  payment were waiting;
- a bank outage during a chat transfer threw the details away, before or after
  the PIN;
- a meter or smartcard check that never reached the provider blamed the number;
- a new request typed at an airtime/data step was ignored;
- the sign-in nudge, the timeout notice and a failed face-check link said the
  wrong thing;
- the signup form counted steps that most people never see, and its privacy
  notice left out the NIN and the face image.
"""
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.models import Transaction, WemaFaceSession
from whatsapp import router
from whatsapp.models import PendingAction, WaOnboarding
from whatsapp.test_chat_followups import ACCOUNT, ChatTestCase, NAME_ENQUIRY, _out
from whatsapp.test_face_kyc import FACE_ON, VERIFIED_BVN
from whatsapp.test_flows import MSISDN, _make_user

#: A provider that could not be asked at all.
DOWN = {"success": False, "unreachable": True}


def _said(before: int) -> str:
    return "\n".join(_out()[before:])


# --------------------------------------------------------------------------- #
# 1-2. Messages typed beside an open PIN reset / identity check
# --------------------------------------------------------------------------- #
@override_settings(TESTING=False, DEBUG=False)
class PinResetCardReplyTests(TestCase):
    """The live reset opens on the SMS code page. Typing beside it used to get
    the PAYMENT card's replies: "Your payment is still waiting. Tap *Use PIN*",
    a "continue" that re-sent a payment card past the code page, and "I did not
    get SMS" read as a new request ("leaving that payment unconfirmed")."""

    def setUp(self):
        cache.clear()
        self.user = _make_user()
        self.cards = []
        self.texts = []
        for target, kw in (("flows_live", {"return_value": True}),
                           ("send_flow", {"side_effect": self._card}),
                           ("sms_live", {"return_value": True}),
                           ("send_sms", {"side_effect": self._sms})):
            p = patch(f"whatsapp.router.{target}", **kw)
            p.start()
            self.addCleanup(p.stop)
        router._start_pin_reset(self.user, MSISDN)
        self.pa = PendingAction.objects.get(msisdn=MSISDN, action_type="setpin")

    def _card(self, msisdn, token, **kw):
        self.cards.append(kw)
        return {"success": True}

    def _sms(self, phone, text):
        self.texts.append(text)
        return {"success": True}

    def say(self, text):
        before = len(_out())
        router.handle_inbound(MSISDN, text)
        return _said(before)

    def test_a_code_typed_in_the_chat_is_pointed_back_to_the_reset_card(self):
        from whatsapp.flows import CODE_SCREEN

        self.assertEqual(self.say("123456"), "")
        again = self.cards[-1]
        self.assertNotIn("payment", again["body"].lower())
        self.assertIn("Please don't type your PIN or code here", again["body"])
        self.assertEqual((again["screen"], again["cta"]), (CODE_SCREEN, "Reset PIN"))
        self.assertEqual(len(self.texts), 1)                 # the code they hold still works
        self.assertTrue(PendingAction.objects.filter(pk=self.pa.pk).exists())
        self.assertIn("*Reset PIN*", self.say("123456"))     # the card's real button

    def test_continue_resends_the_reset_card_at_the_code_page(self):
        from whatsapp.flows import CODE_SCREEN

        out = self.say("continue")
        self.assertIn("sent the secure screen again", out)
        self.assertEqual(len(self.cards), 2)
        again = self.cards[-1]
        self.assertEqual(again["screen"], CODE_SCREEN)
        self.assertEqual(again["cta"], "Reset PIN")
        self.assertNotEqual(again.get("header"), "Confirm payment")
        self.assertEqual(len(self.texts), 1)                 # no new code for "continue"
        self.pa.refresh_from_db()
        self.assertIn("pin_reset_otp_hash", self.pa.payload)

    def test_i_did_not_get_the_sms_sends_a_new_code_through_the_reset(self):
        for i, text in enumerate(("I did not get sms", "resend", "I haven't received the code",
                                  "send me the code again")):
            with self.subTest(text=text):
                out = self.say(text)
                self.assertNotIn("leaving that payment", out)
                self.assertNotIn("Report a problem", out)
                self.assertIn("We sent a code by SMS", out)
                self.assertEqual(len(self.texts), 2 + i)     # one more code each time
                live = PendingAction.objects.get(msisdn=MSISDN, action_type="setpin")
                self.assertIn("pin_reset_otp_hash", live.payload)

    def test_a_payment_typed_beside_the_reset_is_not_a_resend(self):
        out = self.say("send 5k to Ada again")
        self.assertIn("leaving the PIN reset", out)
        self.assertEqual(len(self.texts), 1)                 # no second code

    def test_no_cancels_the_reset_not_a_payment(self):
        before = len(_out())
        router._advance(self.pa, self.user, MSISDN, "no")
        out = _said(before)
        self.assertIn("cancelled the PIN reset", out)
        self.assertNotIn("payment", out.lower())
        self.assertFalse(PendingAction.objects.filter(msisdn=MSISDN).exists())

    def test_after_the_code_the_reminder_is_about_choosing_the_pin(self):
        self.pa.payload.pop("pin_reset_otp_hash")
        self.pa.save(update_fields=["payload"])
        cache.add(router._card_due_key(MSISDN), True, 30)    # a card went out just now
        out = self.say("246810")                             # a new PIN typed in chat
        self.assertIn("Please don't type your PIN here", out)
        self.assertIn("*Reset PIN*", out)
        self.assertNotIn("payment", out.lower())
        cache.clear()
        self.say("246810")
        self.assertEqual(self.cards[-1]["cta"], "Set PIN")   # the page that chooses it


@override_settings(TESTING=False, DEBUG=False, RATELIMIT_ENABLE=True)
class PinResetSmsCapTests(TestCase):
    """"resend" sends a new code each time; one account gets five an hour."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = _make_user()
        self.texts = []
        for target, kw in (("flows_live", {"return_value": True}),
                           ("send_flow", {"return_value": {"success": True}}),
                           ("sms_live", {"return_value": True}),
                           ("send_sms", {"side_effect": lambda phone, text: (
                               self.texts.append(text) or {"success": True})})):
            p = patch(f"whatsapp.router.{target}", **kw)
            p.start()
            self.addCleanup(p.stop)

    def test_the_sixth_code_in_an_hour_is_refused_and_the_open_reset_kept(self):
        for _ in range(router.PIN_RESET_SMS_PER_HOUR):
            router._start_pin_reset(self.user, MSISDN)
        live = PendingAction.objects.get(msisdn=MSISDN, action_type="setpin")
        before = len(_out())
        router._start_pin_reset(self.user, MSISDN)
        self.assertIn("several PIN reset codes", _said(before))
        self.assertEqual(len(self.texts), router.PIN_RESET_SMS_PER_HOUR)
        # The last code sent still works: its reset was not cleared.
        self.assertTrue(PendingAction.objects.filter(pk=live.pk).exists())


    def test_the_day_cap_holds_after_the_hour_resets(self):
        from django.core.cache import cache

        for _ in range(router.PIN_RESET_SMS_PER_DAY):
            cache.delete(f"wa:pin-reset-sms:{self.user.pk}")   # a new hour
            router._start_pin_reset(self.user, MSISDN)
        cache.delete(f"wa:pin-reset-sms:{self.user.pk}")
        before = len(_out())
        router._start_pin_reset(self.user, MSISDN)
        self.assertIn("several PIN reset codes", _said(before))
        self.assertEqual(len(self.texts), router.PIN_RESET_SMS_PER_DAY)

    def test_a_send_refused_by_the_hour_does_not_spend_the_day(self):
        from django.core.cache import cache

        for _ in range(router.PIN_RESET_SMS_PER_HOUR + 3):
            router._start_pin_reset(self.user, MSISDN)
        self.assertEqual(cache.get(f"wa:pin-reset-sms-day:{self.user.pk}"),
                         router.PIN_RESET_SMS_PER_HOUR)

class UnlockCardReplyTests(TestCase):
    """The identity re-check ("unlock") card's button is *Verify identity*, and
    there is no payment behind it."""

    def setUp(self):
        self.user = _make_user()
        self.pa = router._new_flow(self.user, MSISDN, "unlock", router.FLOW_PIN_STATE, {})

    def test_a_stray_message_names_the_identity_check(self):
        before = len(_out())
        router._advance(self.pa, self.user, MSISDN, "1234")    # the PIN, typed in chat
        out = _said(before)
        self.assertIn("*Verify identity*", out)
        self.assertNotIn("payment", out.lower())
        self.assertNotIn("Use PIN", out)

    def test_continue_when_the_card_cannot_be_resent_names_the_right_button(self):
        before = len(_out())
        with patch.object(router, "_send_pin_flow", return_value=False):
            router._advance(self.pa, self.user, MSISDN, "continue")
        out = _said(before)
        self.assertIn("*Verify identity*", out)
        self.assertNotIn("Use PIN", out)

    def test_cancel_does_not_mention_a_payment(self):
        before = len(_out())
        router._advance(self.pa, self.user, MSISDN, "no")
        out = _said(before)
        self.assertIn("Nothing was changed", out)
        self.assertNotIn("payment", out.lower())
        self.assertFalse(PendingAction.objects.filter(pk=self.pa.pk).exists())


# --------------------------------------------------------------------------- #
# 3-4. A bank outage during a chat transfer keeps the details
# --------------------------------------------------------------------------- #
class NameCheckOutageTests(ChatTestCase):

    def test_an_outage_before_the_pin_keeps_the_draft_and_continue_retries(self):
        self.enquiry.return_value = DOWN
        out = self.say(f"Send 1800 to Access Bank {ACCOUNT}")
        self.assertIn("temporarily unavailable", out)
        self.assertIn("Nothing was sent", out)
        self.assertIn("continue", out)
        draft = PendingAction.objects.get(user=self.user, action_type="transfer")
        self.assertEqual(draft.state, router.NAME_RETRY_STATE)

        self.enquiry.return_value = NAME_ENQUIRY
        again = self.say("continue")
        self.assertIn("Confirm transfer", again)
        self.assertIn("₦1,800.00", again)
        self.assertIn("BRIGHTWAY ENTERPRISE", again)
        self.assertEqual(self.enquiry.call_args.args, (ACCOUNT, "044"))

    def test_a_new_request_at_the_retry_step_starts_that_instead(self):
        self.enquiry.return_value = DOWN
        self.say(f"Send 1800 to Access Bank {ACCOUNT}")
        out = self.say("balance")
        self.assertIn("leaving that", out)
        self.assertFalse(PendingAction.objects.filter(
            user=self.user, action_type="transfer").exists())


@patch.object(router, "_ENQUIRY_RETRY_WAIT", 0)
class NameCheckOutageAfterPinTests(ChatTestCase):
    """The fresh name check after the PIN could not reach the bank."""

    def _armed(self):
        out = self.say(f"Send 1800 to Access Bank {ACCOUNT}")
        self.assertIn("Confirm transfer", out)
        return PendingAction.objects.get(user=self.user, action_type="transfer")

    def test_the_outage_is_named_and_the_details_wait_for_a_fresh_pin(self):
        armed = self._armed()
        paid = Transaction.objects.filter(user=self.user).count()
        self.enquiry.return_value = DOWN
        out = self.say("1234")
        self.assertIn("bank is unavailable", out)
        self.assertIn("not sent", out)
        self.assertNotIn("Check the account details", out)
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), paid)
        draft = PendingAction.objects.get(user=self.user, action_type="transfer")
        self.assertNotEqual(draft.pk, armed.pk)            # never the approved action
        self.assertEqual(draft.state, router.NAME_RETRY_STATE)
        self.assertNotIn("name", draft.payload)            # the bank names it again

        self.enquiry.return_value = NAME_ENQUIRY
        again = self.say("continue")
        self.assertIn("Confirm transfer", again)
        draft.refresh_from_db()
        self.assertEqual(draft.state, "pin")               # a new PIN is asked for

    def test_the_secure_form_path_keeps_a_new_draft_too(self):
        armed = self._armed()
        self.enquiry.return_value = DOWN
        outcome = router.run_flow_execution(armed, self.user)
        self.assertEqual(outcome.status, router.OUTCOME_FAILED)
        self.assertIn("bank is unavailable", str(outcome))
        self.assertFalse(PendingAction.objects.filter(pk=armed.pk).exists())
        draft = PendingAction.objects.get(user=self.user, action_type="transfer")
        self.assertEqual(draft.state, router.NAME_RETRY_STATE)


# --------------------------------------------------------------------------- #
# 5. A meter / smartcard check that never reached the provider
# --------------------------------------------------------------------------- #
class BillCheckOutageTests(TestCase):

    def setUp(self):
        self.user = _make_user()

    def test_the_chat_meter_step_says_the_check_is_down(self):
        pa = router._new_flow(self.user, MSISDN, "electricity", "meter", {
            "disco": "1", "meter_type": "prepaid", "meter": "01234567890", "amount": "5000"})
        before = len(_out())
        with patch.object(router, "vtu_verify_customer", return_value=DOWN):
            router._electricity_next(pa, self.user, MSISDN)
        out = _said(before)
        self.assertIn("Meter checks are unavailable right now", out)
        self.assertNotIn("Check the number", out)
        pa.refresh_from_db()
        self.assertEqual(pa.state, "meter")

    def test_a_refused_meter_still_asks_for_the_number(self):
        pa = router._new_flow(self.user, MSISDN, "electricity", "meter", {
            "disco": "1", "meter_type": "prepaid", "meter": "01234567890", "amount": "5000"})
        before = len(_out())
        with patch.object(router, "vtu_verify_customer", return_value={"success": False}):
            router._electricity_next(pa, self.user, MSISDN)
        self.assertIn("Couldn't validate that meter", _said(before))

    def test_the_chat_smartcard_step_says_the_check_is_down(self):
        pa = router._new_flow(self.user, MSISDN, "cable", "iuc", {
            "prov": "2", "plan_code": "dstv-compact", "price": "9000", "plan_name": "Compact"})
        before = len(_out())
        with patch.object(router, "vtu_verify_customer", return_value=DOWN):
            router._advance_cable(pa, self.user, MSISDN, "1234567890")
        out = _said(before)
        self.assertIn("Smartcard checks are unavailable right now", out)
        self.assertNotIn("Check the number", out)

    def test_the_package_recheck_says_the_check_is_down(self):
        from whatsapp.release4 import cable_check_package

        pa = router._new_flow(self.user, MSISDN, "cable", "iuc", {
            "prov": "2", "iuc": "1234567890", "plan_code": "dstv-compact"})
        with patch.object(router, "vtu_verify_customer", return_value=DOWN):
            why, is_limit = cable_check_package(pa, self.user)
        self.assertIn("Smartcard checks are unavailable right now", why)
        self.assertFalse(is_limit)


# --------------------------------------------------------------------------- #
# 6. A new request typed at an airtime / data step
# --------------------------------------------------------------------------- #
class VtuStepRerouteTests(TestCase):
    NEW = "send 5000 to 0123456789 gtb"

    def setUp(self):
        self.user = _make_user()

    def _check_rerouted(self, action, state, payload, advance):
        pa = router._new_flow(self.user, MSISDN, action, state, payload)
        before = len(_out())
        with patch.object(router, "handle_inbound") as inbound:
            advance(pa, self.user, MSISDN, self.NEW)
        inbound.assert_called_once_with(MSISDN, self.NEW)
        self.assertIn("leaving that", _said(before))
        self.assertFalse(PendingAction.objects.filter(pk=pa.pk).exists())

    def test_each_step_starts_the_new_request(self):
        cases = (
            ("airtime", "network", {}, router._advance_airtime),
            ("airtime", "phone", {"net": "1"}, router._advance_airtime),
            ("data", "network", {}, router._advance_data),
            ("data", "phone", {"net": "1", "plan_code": "mtn-1gb", "price": "500",
                               "plan_name": "1GB"}, router._advance_data),
            ("pick_service", "airtime_data", {}, router._advance_pick_service),
            ("pick_service", "bill", {}, router._advance_pick_service),
        )
        for action, state, payload, advance in cases:
            with self.subTest(action=action, state=state):
                self._check_rerouted(action, state, payload, advance)

    def test_a_reply_naming_a_network_is_asked_again(self):
        # "mtn" and "glo" also start an airtime request from scratch, but at
        # this step they are an answer to the question.
        pa = router._new_flow(self.user, MSISDN, "airtime", "phone", {"net": "1"})
        before = len(_out())
        with patch.object(router, "handle_inbound") as inbound:
            router._advance_airtime(pa, self.user, MSISDN, "my mtn line")
        inbound.assert_not_called()
        self.assertIn("Enter a valid phone number", _said(before))
        self.assertTrue(PendingAction.objects.filter(pk=pa.pk).exists())

    def test_an_unclear_answer_is_asked_again(self):
        pa = router._new_flow(self.user, MSISDN, "pick_service", "airtime_data", {})
        before = len(_out())
        router._advance_pick_service(pa, self.user, MSISDN, "hmm")
        self.assertIn("Reply 1 for Airtime or 2 for Data", _said(before))
        self.assertTrue(PendingAction.objects.filter(pk=pa.pk).exists())


# --------------------------------------------------------------------------- #
# 7-9. Sign-in nudge, timeout notice, face-check link
# --------------------------------------------------------------------------- #
class SmallCopyTests(TestCase):

    def test_the_sign_in_nudge_does_not_say_email_code(self):
        from whatsapp.login_flow import STATES

        cache.clear()
        ob = WaOnboarding.objects.create(msisdn=MSISDN, step=STATES[0],
                                         payload={"nonce": "n", "credentials": "c" * 64},
                                         expires_at=timezone.now() + timedelta(minutes=10))
        before = len(_out())
        router._advance_onboarding(ob, MSISDN, "hello")
        out = _said(before)
        self.assertIn("enter your code and PIN", out)
        self.assertNotIn("email code", out)

    def _expire(self, user, action_type, state):
        pa = router._new_flow(user, MSISDN, action_type, state, {})
        PendingAction.objects.filter(pk=pa.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        before = len(_out())
        self.assertTrue(router._announce_timeout(MSISDN))
        return _said(before)

    def test_a_form_that_expired_days_ago_is_cleared_without_a_notice(self):
        user = _make_user()
        pa = router._new_flow(user, MSISDN, "transfer", "amount", {})
        PendingAction.objects.filter(pk=pa.pk).update(
            expires_at=timezone.now() - timedelta(days=3))
        before = len(_out())
        self.assertFalse(router._announce_timeout(MSISDN))
        self.assertEqual(_said(before), "")
        self.assertFalse(PendingAction.objects.filter(pk=pa.pk).exists())

    def test_only_a_money_flow_timeout_says_nothing_was_charged(self):
        user = _make_user()
        self.assertIn("nothing was charged", self._expire(user, "transfer", "amount"))
        out = self._expire(user, "beneficiary", router.BENEFICIARY_STATE)
        self.assertIn("That request timed out", out)
        self.assertNotIn("charged", out)


@override_settings(WEMA=FACE_ON)
class FaceLinkSendFailureTests(TestCase):

    def test_a_link_that_did_not_send_is_said_and_the_step_stays(self):
        from whatsapp.test_face_kyc import MSISDN as FACE_MSISDN, _user

        user = _user()
        pa = PendingAction.objects.create(
            user=user, msisdn=FACE_MSISDN, action_type="kyc", state=router.FACE_ID_STATE,
            payload={}, expires_at=router._flow_deadline(router.FACE_ID_STATE))
        with patch.object(router, "send_cta_url", return_value={"success": False}), \
                patch.object(router, "reply") as rep, \
                patch.object(router, "_kyc_next") as moved_on:
            router._kyc_send_face_link(pa, user, FACE_MSISDN, "bvn", VERIFIED_BVN)
        moved_on.assert_not_called()
        self.assertIn("couldn't send the face check link", rep.call_args.args[1])
        pa.refresh_from_db()
        self.assertEqual(pa.state, router.FACE_ID_STATE)
        self.assertFalse(WemaFaceSession.objects.filter(user=user).exists())


# --------------------------------------------------------------------------- #
# 10. Signup Flow copy (pin_flow.json - re-publish to Meta to go live)
# --------------------------------------------------------------------------- #
class SignupFlowCopyTests(TestCase):
    FLOW = Path(__file__).resolve().parent / "flow_assets" / "pin_flow.json"

    def setUp(self):
        self.screens = {s["id"]: s for s in json.loads(self.FLOW.read_text())["screens"]}

    def _texts(self, sid):
        return [c.get("text") for c in self.screens[sid]["layout"]["children"]]

    def test_the_first_steps_do_not_count_to_five(self):
        # Most signups leave the form for the web page after step 2, so "of 5"
        # promised three steps that never came.
        for sid in ("SIGNUP_DETAILS", "SIGNUP_SCREEN", "VERIFY_PASSWORD"):
            with self.subTest(sid=sid):
                self.assertFalse([t for t in self._texts(sid) if t and "of 5" in t])

    def test_the_privacy_notice_names_nin_and_the_face_image(self):
        notice = " ".join(t for t in self._texts("PRIVACY_NOTICE") if t)
        self.assertIn("NIN", notice)
        self.assertIn("face image", notice)

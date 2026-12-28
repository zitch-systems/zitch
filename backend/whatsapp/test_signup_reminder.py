"""One reminder for a sign-up left unfinished, and what the page does while the
bank is not answering (whatsapp/signup_reminder.py, signup_web._bvn_start)."""
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.utils import timezone

from wallet.models import WemaProvisioningAttempt

from . import signup_reminder, signup_web
from .models import ConversationState, PendingAction, SignupReminder, WaMessageLog
from .signup_web import DONE
from .test_signup_web import BVN, MSISDN, _LinkBase

User = get_user_model()
NOON = datetime(2026, 12, 28, 12, 0, tzinfo=ZoneInfo("Africa/Lagos"))


def _down(user, bvn=""):
    return JsonResponse({"message": "Our bank could not start verification right now.",
                         "code": "bank_unavailable"}, status=502)


class _Base(_LinkBase):

    def setUp(self):
        super().setUp()
        User.objects.filter(pk=self.user.pk).update(signup_pin="hash")
        self.user.refresh_from_db()
        self.wrote(NOON)
        PendingAction.objects.update(created=NOON, expires_at=NOON + timedelta(minutes=30))

    def wrote(self, at, text="hi"):
        row = WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.IN, text=text,
                                          processed_at=at)
        WaMessageLog.objects.filter(pk=row.pk).update(created=at)

    def run_at(self, **after):
        now = NOON + timedelta(**after)
        with patch("django.utils.timezone.now", return_value=now):
            return signup_reminder.send_due()

    def body(self):
        return self.cta.call_args.args[1]


class LeftEarlyTests(_Base):

    def test_it_goes_an_hour_after_they_stop_with_a_fresh_button(self):
        self.assertEqual(self.run_at(minutes=59), 0)
        self.assertEqual(self.run_at(minutes=61), 1)
        msisdn, body, url = self.cta.call_args.args
        self.assertEqual(msisdn, MSISDN)
        self.assertIn("BVN and NIN", body)
        self.assertNotIn(self.path, url)
        self.assertEqual(self.cta.call_args.kwargs["cta"], "Continue")

    def test_it_is_sent_once_only(self):
        self.run_at(minutes=61)
        PendingAction.objects.update(created=NOON + timedelta(hours=2))
        self.assertEqual(self.run_at(hours=5), 0)
        self.assertEqual(self.cta.call_count, 1)

    def test_someone_still_chatting_is_not_interrupted(self):
        self.wrote(NOON + timedelta(minutes=50))
        self.assertEqual(self.run_at(minutes=61), 0)
        self.assertEqual(self.run_at(minutes=111), 1)

    def test_with_the_account_number_already_there_it_only_asks_them_to_finish(self):
        self.verified()
        self.run_at(minutes=61)
        self.assertNotIn("BVN", self.body())
        self.assertIn("Tap Continue to finish", self.body())

    def test_a_finished_sign_up_is_left_alone(self):
        PendingAction.objects.update(state=DONE)
        self.assertEqual(self.run_at(minutes=61), 0)
        PendingAction.objects.update(state="open")
        User.objects.filter(pk=self.user.pk).update(transaction_pin="hash")
        self.assertEqual(self.run_at(minutes=61), 0)

    def test_not_after_whatsapps_24_hours(self):
        PendingAction.objects.update(created=NOON + timedelta(hours=10))
        self.assertEqual(self.run_at(hours=24), 0)

    def test_not_to_someone_who_ever_said_stop(self):
        self.wrote(NOON - timedelta(days=9), "Stop.")
        self.assertEqual(self.run_at(minutes=61), 0)

    def test_not_while_a_person_from_support_has_the_chat(self):
        ConversationState.objects.create(msisdn=MSISDN, status=ConversationState.HUMAN)
        self.assertEqual(self.run_at(minutes=61), 0)

    def test_not_to_a_suspended_customer(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.run_at(minutes=61), 0)

    def test_not_to_someone_support_has_to_help(self):
        from .router import record_existing_customer

        record_existing_customer(self.user, "bvn")
        self.assertEqual(self.run_at(minutes=61), 0)

    def test_nothing_goes_out_at_night_and_it_goes_in_the_morning(self):
        PendingAction.objects.update(created=NOON + timedelta(hours=9, minutes=30))
        self.wrote(NOON + timedelta(hours=9, minutes=30))
        self.assertEqual(self.run_at(hours=10, minutes=31), 0)      # 22:31
        self.assertEqual(self.run_at(hours=18, minutes=59), 0)      # 06:59
        self.assertEqual(self.run_at(hours=19, minutes=1), 1)       # 07:01

    def test_a_refusal_is_tried_again_and_an_unclear_answer_is_not(self):
        self.cta.return_value = {"success": False, "retryable": True}
        self.run_at(minutes=61)
        self.assertEqual(self.run_at(minutes=62), 0)
        self.cta.return_value = {"success": True}
        self.assertEqual(self.run_at(minutes=70), 1)
        SignupReminder.objects.all().delete()
        PendingAction.objects.update(created=NOON, state="open")
        self.cta.return_value = {"success": False, "uncertain": True}
        self.run_at(minutes=61)
        calls = self.cta.call_count
        self.run_at(minutes=90)
        self.assertEqual(self.cta.call_count, calls)


class BankDownTests(_Base):

    def fail(self, **after):
        self.start_bvn.side_effect = _down
        with patch("django.utils.timezone.now", return_value=NOON + timedelta(**after)):
            return self.post("bvn_start", bvn=BVN, via="sms")

    def bank_answers_someone(self, **after):
        other = User.objects.create(username="other", phone="08099990000")
        row = WemaProvisioningAttempt.objects.create(
            user=other, tracking_id="T-9", identity_type="bvn", identity_hash="o" * 64,
            identity_last4="0000", expires_at=NOON + timedelta(hours=1))
        WemaProvisioningAttempt.objects.filter(pk=row.pk).update(created=NOON + timedelta(**after))

    def test_the_page_is_told_to_keep_trying_and_that_we_will_write(self):
        answer = self.fail(minutes=1)
        self.assertEqual(answer.status_code, 503)
        self.assertIs(answer.json()["bank_down"], True)
        self.assertIn("message you on WhatsApp", answer.json()["message"])

    def test_the_page_does_not_promise_a_message_that_will_not_come(self):
        SignupReminder.objects.create(user=self.user)
        self.assertNotIn("message you", self.fail(minutes=1).json()["message"])

    def test_a_bvn_the_bank_turned_down_is_not_an_outage(self):
        self.start_bvn.side_effect = lambda user, bvn="": JsonResponse(
            {"message": "Invalid BVN"}, status=502)
        self.assertNotIn("bank_down", self.post("bvn_start", bvn=BVN, via="sms").json())

    def test_it_goes_soon_after_the_bank_answers_someone_again(self):
        self.fail(minutes=1)
        self.assertEqual(self.run_at(minutes=15), 0)
        self.bank_answers_someone(minutes=16)
        self.assertEqual(self.run_at(minutes=17), 1)
        self.assertIn("wasn't responding", self.body())

    def test_with_nobody_else_trying_it_goes_after_an_hour_without_errors(self):
        self.fail(minutes=1)
        self.fail(minutes=20)
        self.assertEqual(self.run_at(minutes=70), 0)
        self.assertEqual(self.run_at(minutes=81), 1)

    def test_an_answer_from_before_the_error_says_nothing(self):
        self.bank_answers_someone(minutes=1)
        self.fail(minutes=5)
        self.assertEqual(self.run_at(minutes=20), 0)

    def test_the_page_still_trying_is_given_time(self):
        self.fail(minutes=1)
        self.bank_answers_someone(minutes=2)
        self.assertEqual(self.run_at(minutes=5), 0)

    def test_once_the_bank_takes_their_own_try_the_error_is_forgotten(self):
        self.fail(minutes=1)
        self.start_bvn.side_effect = lambda user, bvn="": self._bank_sends_code()
        # On the real clock the link of NOON has closed by 12:30 that day.
        with patch("django.utils.timezone.now", return_value=NOON + timedelta(minutes=2)):
            self.assertEqual(self.post("bvn_start", bvn=BVN, via="sms").status_code, 200)
        self.assertNotIn("bank_down_at", self.action().payload)

    def test_a_new_link_remembers_the_error(self):
        self.fail(minutes=1)
        with patch("django.utils.timezone.now", return_value=NOON + timedelta(minutes=3)):
            signup_web.start(self.user, MSISDN)
        self.assertIn("bank_down_at", self.action(state="open").payload)

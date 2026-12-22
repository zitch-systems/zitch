"""A failed try on the bank's face page is not the end of the link.

22 Dec 2026: the bank's page answered "Something went wrong. Please try again" and
posted a failure. That first failure closed the customer's session, so a pass on
the same link afterwards would have matched nothing and been thrown away. The
customer was told nothing in the chat, and our log held no reason.
"""
import time
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import AccessToken, User, hash_identifier
from wallet.models import CustomerNotice, WemaFaceSession
from wallet.services import attach_existing_bank_account, get_or_create_wallet
from whatsapp.models import PendingAction, WaMessageLog, WebhookEvent, WhatsAppLink

BVN = "22222222222"
MSISDN = "2348070000001"
WEMA = {"CALLBACK_TOKEN": "tok", "CALLBACK_TOKEN_PREV": "", "CALLBACK_ENFORCE_IPS": False,
        "CALLBACK_IPS": [], "FACE_CALLBACK_IPS": ["9.9.9.9"], "KEYS": {"wallet": "k"},
        "CHANNEL_ID": "CHAN-GUID", "SIMULATION": False, "FACE_CB_MODE": "registered",
        "FACE_CALLBACK_ORIGINS": ["https://face.example"], "BASE_URL": "https://bank.example",
        "FACE_VERIFY_URL": "https://face.example/"}
FAILED = {"success": False, "c_id": "", "id": BVN, "id_type": "bvn"}
PASSED = {"success": True, "c_id": "COR-2", "id": BVN, "id_type": "bvn"}


@override_settings(WEMA=WEMA, ZITCH_LINKS={"API_BASE": "https://api.zitch.ng"})
class FailedTryTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="retry", phone="08070000001")
        self.session = self.open_session("first-link")
        self.create = self.enterContext(mock.patch(
            "utility.wema.create_wallet_with_face", return_value={"success": True}))
        self.enterContext(mock.patch(
            "wallet.services.attach_existing_bank_account", return_value=(None, "pending")))

    def open_session(self, state, *, user=None, minutes=20):
        return WemaFaceSession.objects.create(
            user=user or self.user, state=state, identity_type="bvn",
            identity_hash=hash_identifier(BVN),
            expires_at=timezone.now() + timedelta(minutes=minutes))

    def result(self, body, path="/webhooks/wema/face", *, browser=False):
        """What the bank's page sends: from its server, or from the customer's browser."""
        sent_from = {"HTTP_ORIGIN": "https://face.example"} if browser else {}
        with self.captureOnCommitCallbacks(execute=True):
            answer = self.client.post(path, body, content_type="application/json", **sent_from)
        self.assertEqual(answer.status_code, 200)
        self.session.refresh_from_db()
        self.user.refresh_from_db()

    def link(self, **values):
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.IN, text="hi")


class SameLinkTests(FailedTryTestCase):
    def test_a_pass_after_a_failed_try_on_the_same_link_counts(self):
        self.result(FAILED)
        self.assertFalse(self.user.bvn_verified)
        self.result(PASSED)
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual(self.session.status, WemaFaceSession.VERIFIED)
        self.assertEqual(self.session.correlation_id, "COR-2")

    def test_many_failed_tries_still_leave_the_link_usable(self):
        for _ in range(8):
            self.result(FAILED)
        self.assertEqual(self.session.status, WemaFaceSession.FAILED)
        self.result(PASSED)
        self.assertTrue(self.user.bvn_verified)

    def test_the_app_is_told_the_try_failed(self):
        """The app and the sign-up page wait on this status to offer a retry."""
        self.result(FAILED)
        token = AccessToken.issue(self.user).key
        answer = self.client.post("/api/kyc/face/status/", {
            "access_token": token, "session": self.session.state},
            content_type="application/json").json()
        self.assertEqual(answer["status"], "failed")

    def test_a_pass_after_the_link_ran_out_counts_for_nothing(self):
        self.result(FAILED)
        WemaFaceSession.objects.filter(pk=self.session.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        self.result(PASSED)
        self.assertFalse(self.user.bvn_verified)
        self.create.assert_not_called()

    def test_a_pass_is_still_single_use(self):
        self.result(FAILED)
        self.result(PASSED)
        with mock.patch("wallet.wema_callbacks._tell_whatsapp_face_passed") as told:
            self.result(PASSED)
        told.assert_not_called()

    def test_a_failed_try_on_two_accounts_verifies_neither(self):
        rival = User.objects.create_user(username="rival", phone="08070000009")
        self.open_session("rival-link", user=rival)
        self.result(FAILED)     # ambiguous already: nobody's session is touched
        self.result(PASSED)
        rival.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertFalse(rival.bvn_verified)

    @override_settings(WEMA={**WEMA, "FACE_CB_MODE": "session"})
    def test_a_result_for_another_identity_still_spends_the_link(self):
        path = f"/webhooks/wema/face?s={self.session.state}"
        self.result(FAILED, path)
        self.result({**PASSED, "id": "33333333333"}, path)
        self.assertEqual(self.session.status, WemaFaceSession.FAILED)
        self.result(PASSED, path)
        self.assertFalse(self.user.bvn_verified)

    def test_a_refusal_by_the_bank_still_spends_the_link(self):
        """The bank looked at the pass and said no: that link is finished."""
        self.result(FAILED, browser=True)
        self.create.return_value = {"success": False, "account_state": "rejected",
                                    "failure_category": "invalid_correlation"}
        self.result(PASSED, browser=True)
        self.assertFalse(self.user.bvn_verified)
        self.create.return_value = {"success": True}
        self.result(PASSED, browser=True)
        self.assertFalse(self.user.bvn_verified)

    def test_a_long_message_does_not_hold_the_service(self):
        """Anyone can post here, by naming the page's own address as the origin. One
        60 KB word in the message kept every other request waiting for six seconds."""
        started = time.process_time()
        self.result({**FAILED, "message": "x" * 60_000}, browser=True)
        self.assertLess(time.process_time() - started, 2)

    def test_the_same_pass_posted_twice_does_not_reopen_an_older_failed_link(self):
        """A result can arrive twice. The second post of a pass must not find the
        customer's earlier failed link and ask the bank for an account again."""
        self.result(FAILED)
        latest = self.open_session("second-link")
        self.result(PASSED)
        latest.refresh_from_db()
        self.assertEqual(latest.status, WemaFaceSession.VERIFIED)
        self.create.assert_called_once()
        self.result(PASSED)
        self.create.assert_called_once()
        self.assertEqual(self.session.status, WemaFaceSession.FAILED)

    def failed_on_another_account(self, *, minutes):
        other = User.objects.create_user(username="other", phone="08070000002")
        session = self.open_session("other-link", user=other, minutes=minutes)
        WemaFaceSession.objects.filter(pk=session.pk).update(
            status=WemaFaceSession.FAILED, account_failure_category=WemaFaceSession.NOT_PASSED)
        return other

    def test_two_accounts_on_one_identity_verify_neither_after_a_failed_try(self):
        """The failed link can still be completed, so the pass could be for either."""
        other = self.failed_on_another_account(minutes=10)
        self.result(PASSED)
        other.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertFalse(other.bvn_verified)
        self.create.assert_not_called()

    def test_a_dead_link_on_another_account_does_not_block_this_customer(self):
        self.failed_on_another_account(minutes=-1)
        self.result(PASSED)
        self.assertTrue(self.user.bvn_verified)

    def test_a_failed_try_keeps_the_record_of_a_bank_that_did_not_answer(self):
        """The bank may have opened an account for the first pass: that must not be
        rewritten as "the bank was never asked"."""
        self.create.return_value = {"success": False, "account_state": "unknown",
                                    "failure_category": "gateway_unavailable"}
        self.result(PASSED, browser=True)
        self.result(FAILED, browser=True)
        self.assertEqual(self.session.status, WemaFaceSession.PENDING)
        self.assertEqual(self.session.account_failure_category, "gateway_unavailable")
        self.assertFalse(self.session.opened_nothing)
        self.create.return_value = {"success": True}
        self.result(PASSED, browser=True)
        self.assertTrue(self.user.bvn_verified)

    def test_a_pass_from_the_browser_is_still_proven_with_the_bank(self):
        self.result(FAILED, browser=True)
        self.result(PASSED, browser=True)
        self.create.assert_called_once()
        self.assertEqual(self.create.call_args.kwargs["correlation_id"], "COR-2")
        self.assertTrue(self.user.bvn_verified)

    def test_an_approved_recovery_survives_a_failed_try(self):
        self.user.bvn_verified, self.user.bvn_hash = True, hash_identifier(BVN)
        self.user.save(update_fields=["bvn_verified", "bvn_hash"])
        WemaFaceSession.objects.filter(pk=self.session.pk).update(is_account_recovery=True)
        self.result(FAILED)
        self.session.refresh_from_db()
        self.assertFalse(self.session.opened_nothing)
        with mock.patch("wallet.wema_callbacks.wema_provider.get_account_details",
                        return_value={"account_lookup_state": "not_found"}) as lookup:
            self.result(PASSED)
        lookup.assert_called_once()     # the recovery's own bank check still runs
        self.assertEqual(self.session.status, WemaFaceSession.VERIFIED)
        self.create.assert_called_once()


class TellTheCustomerTests(FailedTryTestCase):
    def setUp(self):
        super().setUp()
        self.link()
        self.reply = self.enterContext(mock.patch("whatsapp.router.reply", return_value={
            "success": True, "message_id": "wamid.X"}))

    def test_the_chat_says_the_check_failed_and_what_to_do(self):
        self.result(FAILED)
        self.reply.assert_called_once()
        text = self.reply.call_args.args[1]
        self.assertIn("face check", text)
        self.assertIn("same link", text)
        self.assertIn("*6*", text)
        self.assertIn("SMS", text)
        self.assertNotIn(BVN, text)

    def test_when_the_banks_page_broke_it_does_not_blame_the_photo(self):
        """What the page posts on Close is what the customer saw. These four are what
        its code shows for its own server, connection and unknown errors (22 Dec 2026)."""
        for number, message in enumerate((
                "Oops! Something went wrong. Please try again.",
                "There seems to be a network error, please try again.",
                "There seems to be a connection timeout, please try again.",
                "An error occurred. Please try again.")):
            with self.subTest(message=message):
                self.reply.reset_mock()
                self.session = self.open_session(f"link-{number}")
                self.result({**FAILED, "error": message, "message": message})
                self.reply.assert_called_once()
                text = self.reply.call_args.args[1]
                self.assertIn("partner bank's face check page", text)
                self.assertIn("not your photo", text)
                self.assertNotIn("light", text)
                self.assertIn("*6*", text)
                self.assertIn("SMS OTP", text)

    def test_when_the_face_did_not_match_it_says_how_to_do_better(self):
        self.result({**FAILED, "message": "Your facial recognition has failed. We will get "
                                          "in touch with you as soon as possible."})
        self.assertIn("good light", self.reply.call_args.args[1])

    def test_eight_failures_in_a_minute_are_one_message(self):
        for _ in range(8):
            self.result(FAILED)
        self.reply.assert_called_once()
        self.assertEqual(CustomerNotice.objects.count(), 1)

    def test_a_customer_with_an_account_is_sent_to_verification_not_add_money(self):
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0100000456"
        wallet.save(update_fields=["account_number"])
        self.result(FAILED)
        text = self.reply.call_args.args[1]
        self.assertIn("*verify*", text)
        self.assertNotIn("*6*", text)

    def test_sms_is_only_suggested_where_it_is_offered(self):
        """Reply 6 has no SMS code for a customer the bank already has an account for."""
        from wallet.notices import face_failed_text
        from whatsapp.models import AuditLog

        self.assertIn("SMS OTP", face_failed_text(self.user, "bvn"))
        AuditLog.objects.create(actor_type="system", action="wema.existing_customer_review",
                                target=f"user:{self.user.pk}", after={"identity_type": "bvn"})
        self.assertNotIn("SMS", face_failed_text(self.user, "bvn"))
        self.assertIn("*6*", face_failed_text(self.user, "bvn"))

    def test_outside_the_24_hour_window_it_goes_as_the_approved_template(self):
        WaMessageLog.objects.all().delete()
        with mock.patch("whatsapp.router.reply_template", return_value={
                "success": True, "message_id": "wamid.T"}) as template:
            self.result(FAILED)
        self.reply.assert_not_called()
        summary, reference = template.call_args.args[2]
        self.assertIn("face check didn't go through", summary)
        self.assertNotIn("\n", summary)
        self.assertNotIn("*", summary)
        self.assertEqual(reference, "BVN face check")

    def test_a_customer_already_on_a_new_link_is_not_sent_to_the_old_one(self):
        from wallet.notices import notice_unavailable

        self.result(FAILED)
        row = CustomerNotice.objects.get().deliveries.get()
        self.open_session("second-link")
        self.assertEqual(notice_unavailable(row), "no_longer_owed")

    def test_nothing_is_said_once_they_have_passed(self):
        from wallet.notices import notice_unavailable, queue_face_failed

        self.result(FAILED)
        row = CustomerNotice.objects.get().deliveries.get()
        self.assertEqual(notice_unavailable(row), "")
        self.result(PASSED)
        row.notice.refresh_from_db()
        self.assertEqual(notice_unavailable(row), "no_longer_owed")
        self.assertEqual(queue_face_failed(self.user, "bvn", self.session.pk), [])

    def test_the_sign_up_page_tells_its_own_customer(self):
        PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="signup_web", state="open",
            payload={"face_session": self.session.state},
            expires_at=timezone.now() + timedelta(minutes=10))
        self.result(FAILED)
        self.reply.assert_not_called()


class EvidenceTests(FailedTryTestCase):
    def test_the_log_says_why_without_the_identity_number(self):
        with self.assertLogs("zitch.security", level="INFO") as logs:
            self.result({**FAILED, "message": f"Face mismatch for {BVN}\nline two"})
        line = next(row for row in logs.output if "wema_face_cb" in row)
        self.assertIn("Face mismatch for", line)
        self.assertIn("keys=", line)
        self.assertNotIn(BVN, line)
        self.assertNotIn("\n", line)

    def test_a_reason_one_level_down_is_logged_too(self):
        with self.assertLogs("zitch.security", level="INFO") as logs:
            self.result({**FAILED, "error": {"code": 40, "detail": f"No match for {BVN}"}})
        line = next(row for row in logs.output if "wema_face_cb" in row)
        self.assertIn("error.detail", line)
        self.assertIn("No match for", line)
        self.assertNotIn(BVN, line)

    def test_a_hostile_body_cannot_flood_or_forge_the_log(self):
        """The body can be posted from a browser."""
        with self.assertLogs("zitch.security", level="INFO") as logs:
            self.result({"message": "z" * 2000, **FAILED,
                         **{f"k{n}\nwema_face_cb success=True {'x' * 100}": "y" for n in range(40)}})
        line = next(row for row in logs.output if "wema_face_cb" in row)
        self.assertNotIn("\n", line)
        self.assertNotIn("success=True", line)
        self.assertLess(len(line), 1500)

    def test_where_the_customer_was_is_not_kept(self):
        """The bank's page adds the customer's exact position to every result. The
        callback log is permanent and has no use for it."""
        self.result({**FAILED, "metadata": {
            "location": {"latitude": 6.4281, "longitude": 3.4219, "city": "Lagos"},
            "device": {"platform": "iPhone"}}})
        kept = WebhookEvent.objects.get(source="wema.face").payload["metadata"]
        self.assertEqual(kept["location"]["latitude"], "[redacted]")
        self.assertEqual(kept["location"]["longitude"], "[redacted]")
        self.assertEqual(kept["device"]["platform"], "iPhone")

    def test_a_failed_try_does_not_page_the_team_every_hour(self):
        """Only the customer can redo a face check: there is nothing to review."""
        self.result(FAILED)
        with mock.patch("utility.alerts.alert") as alert:
            # Imported before setUp replaced it, so this is the real function.
            wallet, detail = attach_existing_bank_account(self.user, using_bvn=True)
        self.assertIsNone(wallet)
        self.assertNotIn("requires review", detail)
        alert.assert_not_called()

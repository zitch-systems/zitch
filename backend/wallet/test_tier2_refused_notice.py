"""The bank refuses a customer's NIN and face check (Tier 2), or never answers.

28 Dec 2026: no answer is not a refusal. The customer is told once that the
verification is ongoing, with nothing to tap and nothing to send again.

26 Dec 2026: sign-up sent the NIN and face check to the bank and, when the bank
refused them, only marked the account. The customer was never told. Now they get
one chat message with a button that opens a fresh page for the NIN and the face
check. Tier 1, the account number and the account itself are never touched.
"""
import time
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User, hash_identifier
from wallet import views
from wallet.alerts import _dispatch_alert
from wallet.models import CustomerNotice, TransactionAlertDelivery as Delivery, Wallet
from wallet.tests import make_user
from whatsapp.models import PendingAction, WaMessageLog, WhatsAppLink

BVN, NIN = "22222222222", "12345678901"
PHONE, MSISDN, NUBAN = "08030000771", "2348030000771", "0123456789"
TIER_1 = {"success": True, "tier": "Tier 1", "name": "ADA EZE"}
TIER_2 = {"success": True, "tier": "Tier 2", "name": "ADA EZE"}
ONGOING = ("⏳ *Tier 2 verification is ongoing.*\n\n"
           "There's nothing you need to do. Your account works as normal.")


@contextmanager
def later(hours):
    """The clock moved on, for the code, the database and the cache alike."""
    now, clock = timezone.now, time.time
    with patch.object(timezone, "now", side_effect=lambda: now() + timedelta(hours=hours)), \
            patch("time.time", side_effect=lambda: clock() + hours * 3600):
        yield


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user, _token = make_user(PHONE, "tier2@example.test", identity_verified=False)
        User.objects.filter(pk=self.user.pk).update(
            bvn_verified=True, bvn_hash=hash_identifier(BVN), bvn_last4=BVN[-4:], tier=1)
        self.user.refresh_from_db()
        Wallet.objects.filter(user=self.user).update(
            account_number=NUBAN, account_name="ADA EZE", bank_name="Wema Bank")
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN,
                                    status=WhatsAppLink.ACTIVE, linked_at=timezone.now())
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.IN, text="hi")
        self.cta = self.enterContext(patch(
            "whatsapp.providers.send_cta_url", return_value={"success": True, "message_id": "wamid.C"}))
        self.template = self.enterContext(patch(
            "whatsapp.router.reply_template", return_value={"success": True, "message_id": "wamid.T"}))
        self.reply = self.enterContext(patch(
            "whatsapp.router.reply", return_value={"success": True, "message_id": "wamid.R"}))
        self.link = self.enterContext(patch(
            "whatsapp.verification_web.face_link", return_value="https://x/face/t"))
        self.enterContext(patch("wallet.views.tier2_face_available", return_value=True))

    def send(self, bank, *, at_signup=True):
        photo = type("Photo", (), {"bank_base64": lambda self: "x"})()
        with patch.object(views.wema_provider, "upgrade_tier2", return_value=bank), \
                patch.object(views.wema_provider, "get_kyc_status", return_value=TIER_1), \
                patch.object(views, "partnership_new_business_allowed", return_value=True), \
                patch.object(views, "_wema_funding_enabled", return_value=True), \
                self.captureOnCommitCallbacks(execute=True):
            data = {"bvn": BVN, "nin": NIN}
            if at_signup:
                data["at_signup"] = True
            return views.upgrade_wema_identity(self.user, data, checked=photo)

    def delivery(self):
        return Delivery.objects.get(notice__kind=CustomerNotice.TIER2_REFUSED)

    def due(self, row):
        Delivery.objects.filter(pk=row.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        return _dispatch_alert(row.pk)


class RefusedTests(_Base):
    def test_a_refused_nin_at_sign_up_is_told_in_the_chat_with_a_button(self):
        self.send({"success": False, "http_status": 400, "message": "NIN validation failed"})
        self.cta.assert_called_once()
        msisdn, body, url = self.cta.call_args.args
        self.assertEqual((msisdn, url), (MSISDN, "https://x/face/t"))
        self.assertIn("Your NIN was not accepted", body)
        self.assertIn("Your account still works as normal", body)
        self.assertEqual(self.cta.call_args.kwargs["cta"], "Enter NIN")
        self.assertNotIn(NIN, body)
        self.assertEqual(self.delivery().state, Delivery.ACCEPTED)

    def test_the_account_keeps_working(self):
        before = User.objects.get(pk=self.user.pk)
        self.send({"success": False, "http_status": 400, "message": "NIN validation failed"})
        after = User.objects.get(pk=self.user.pk)
        self.assertEqual((after.tier, after.is_active, after.bvn_verified), (1, True, True))
        self.assertEqual(after.tier, before.tier)
        self.assertEqual(Wallet.objects.get(user=after).account_number, NUBAN)

    def test_a_refusal_about_the_face_does_not_blame_the_nin(self):
        self.send({"success": False, "http_status": 400, "message": "Face does not match"})
        body = self.cta.call_args.args[1]
        self.assertNotIn("Your NIN was not accepted", body)
        self.assertIn("NIN and face check were not accepted", body)

    def test_no_nin_or_bvn_is_kept_with_the_notice(self):
        self.send({"success": False, "http_status": 400, "message": f"NIN {NIN} not found"})
        notice = CustomerNotice.objects.get()
        kept = f"{notice.subject} {notice.context}"
        self.assertNotIn(NIN, kept)
        self.assertNotIn(BVN, kept)

    def test_a_request_that_never_reached_the_bank_is_not_a_refusal(self):
        self.send({"success": False, "message": "x", "diagnostic": {"error_type": "SSLError"}})
        self.assertFalse(CustomerNotice.objects.exists())

    def test_after_the_chat_window_closed_it_goes_as_the_approved_template(self):
        WaMessageLog.objects.all().delete()
        self.send({"success": False, "http_status": 400, "message": "NIN validation failed"})
        self.cta.assert_not_called()
        _number, name, (summary, _reference) = self.template.call_args.args
        self.assertEqual(name, "txn_alert")
        self.assertIn("NIN was not accepted", summary)
        self.assertIn("Reply 8", summary)
        self.assertNotIn("\n", summary)

    def test_it_waits_until_sign_up_is_finished(self):
        User.objects.filter(pk=self.user.pk).update(transaction_pin="")
        page = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="signup_web", state="open",
            expires_at=timezone.now() + timedelta(minutes=20))
        self.send({"success": False, "http_status": 400, "message": "NIN validation failed"})
        self.cta.assert_not_called()
        self.assertEqual(self.delivery().error_code, "signup_in_progress")
        PendingAction.objects.filter(pk=page.pk).update(state="done")
        self.assertTrue(self.due(self.delivery()))
        self.cta.assert_called_once()

    def test_it_never_closes_a_page_the_customer_is_trying_again_on(self):
        """Sending a new link closes the open one."""
        from whatsapp.verification_web import ACTION_TYPE, PIN

        page = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type=ACTION_TYPE, state=PIN,
            payload={"tier": 2}, expires_at=timezone.now() + timedelta(minutes=10))
        self.send({"success": False, "http_status": 400, "message": "NIN validation failed"},
                  at_signup=False)
        self.link.assert_not_called()
        self.assertEqual(self.delivery().error_code, "retry_page_open")
        PendingAction.objects.filter(pk=page.pk).update(expires_at=timezone.now())
        self.assertTrue(self.due(self.delivery()))
        self.link.assert_called_once()

    def test_not_sent_once_a_new_nin_is_with_the_bank(self):
        User.objects.filter(pk=self.user.pk).update(transaction_pin="")
        PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="signup_web", state="open",
            expires_at=timezone.now() + timedelta(minutes=20))
        self.send({"success": False, "http_status": 400, "message": "NIN validation failed"})
        User.objects.filter(pk=self.user.pk).update(tier2_review="pending")
        self.assertFalse(self.due(self.delivery()))
        self.cta.assert_not_called()
        self.assertEqual(self.delivery().state, Delivery.SKIPPED)

    def test_a_page_that_cannot_open_falls_back_to_plain_words(self):
        self.link.side_effect = ValueError("x")
        self.send({"success": False, "http_status": 400, "message": "NIN validation failed"})
        self.cta.assert_not_called()
        self.assertIn("reply *8*", self.reply.call_args.args[1])


@override_settings(PAYMENT_PROVIDER="wema")
class SweepTests(_Base):
    """The background check on NIN and face checks sent at sign-up."""

    def pending(self, hours, *, marker=True):
        User.objects.filter(pk=self.user.pk).update(
            tier2_review="pending", tier2_review_at=timezone.now() - timedelta(hours=hours), tier_cap=1)
        if marker:
            cache.set(views._TIER2_PENDING_KEY.format(self.user.pk),
                      {"nin": [hash_identifier(NIN), NIN[-4:]], "signup": True,
                       "until": timezone.now().timestamp() + 3600}, 3600)

    def sweep(self, bank):
        from whatsapp.verification_web import check_sent_tier2

        with patch.object(views.wema_provider, "get_kyc_status", return_value=bank) as read, \
                patch("accounts.views.send_tier3_address", return_value=(True, "processing", "")) as sent, \
                self.captureOnCommitCallbacks(execute=True):
            check_sent_tier2()
        self.sent = sent
        return read

    def test_a_check_the_bank_confirmed_is_recorded_without_the_customer_asking(self):
        self.pending(1)
        self.sweep(TIER_2)
        self.user.refresh_from_db()
        self.assertTrue(self.user.nin_verified and self.user.face_verified)
        self.assertEqual((self.user.tier, self.user.tier_cap), (2, 2))    # Tier 3 waits for a tap
        self.cta.assert_not_called()
        self.reply.assert_not_called()

    def test_the_saved_address_then_goes_to_the_bank(self):
        User.objects.filter(pk=self.user.pk).update(address="12 Allen Avenue, Ikeja, Lagos",
                                                    tier3_review="rejected")
        self.pending(1)
        self.sweep(TIER_2)
        self.assertEqual(self.sent.call_args.args[1:], ("12", "Allen Avenue", "Lagos", "Ikeja"))

    def test_still_checking_says_nothing(self):
        self.pending(2)
        self.sweep(TIER_1)
        self.cta.assert_not_called()
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier2_review, "pending")

    def test_no_answer_after_a_day_is_told_once_ever(self):
        self.pending(25, marker=False)
        self.sweep(TIER_1)
        self.sweep(TIER_1)
        self.reply.assert_called_once_with(MSISDN, ONGOING)
        self.pending(26, marker=False)             # sent again, and again no answer
        self.sweep(TIER_1)
        self.reply.assert_called_once()
        # Nothing to do, so no button and no link to do it with.
        self.cta.assert_not_called()
        self.link.assert_not_called()

    def test_after_the_chat_window_closed_it_says_the_same_in_one_line(self):
        WaMessageLog.objects.all().delete()
        self.pending(25, marker=False)
        self.sweep(TIER_1)
        self.reply.assert_not_called()
        _number, name, (summary, reference) = self.template.call_args.args
        self.assertEqual((name, reference), ("txn_alert", "Tier 2"))
        self.assertEqual(summary, "Tier 2 verification is ongoing. There's nothing you need to do. "
                                  "Your account works as normal.")

    def test_a_notice_queued_before_the_change_goes_out_with_the_new_words(self):
        from wallet.notices import queue_notice

        self.pending(30, marker=False)
        queue_notice(self.user, CustomerNotice.TIER2_REFUSED, "no_answer", context={"reason": "no_answer"})
        self.assertTrue(self.due(self.delivery()))
        self.reply.assert_called_once_with(MSISDN, ONGOING)

    def test_an_open_page_does_not_hold_it_back(self):
        """It has no link, so it closes no page."""
        from whatsapp.verification_web import ACTION_TYPE, PIN

        PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type=ACTION_TYPE, state=PIN,
            payload={"tier": 2}, expires_at=timezone.now() + timedelta(minutes=10))
        self.pending(25, marker=False)
        self.sweep(TIER_1)
        self.reply.assert_called_once()

    def test_a_number_that_said_stop_is_not_messaged(self):
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.IN, text="Stop")
        self.pending(25, marker=False)
        self.sweep(TIER_1)
        self.reply.assert_not_called()
        self.template.assert_not_called()
        self.assertEqual(self.delivery().state, Delivery.SKIPPED)

    def test_a_late_yes_is_recorded_instead_of_asking_again(self):
        self.pending(30, marker=False)
        self.sweep(TIER_2)
        self.user.refresh_from_db()
        self.assertTrue(self.user.face_verified)
        self.cta.assert_not_called()

    def test_a_yes_days_after_no_answer_is_still_found(self):
        self.pending(25, marker=False)
        self.sweep(TIER_1)
        self.reply.assert_called_once()
        cache.clear()                               # an hour later
        self.pending(70, marker=False)
        self.sweep(TIER_2)
        self.user.refresh_from_db()
        self.assertTrue(self.user.face_verified)
        self.reply.assert_called_once()

    def test_an_unreachable_bank_is_not_no_answer(self):
        self.pending(25, marker=False)
        self.sweep({"success": False})
        self.cta.assert_not_called()
        self.reply.assert_not_called()
        # The worker sweeps every few seconds; the bank is not asked that often.
        self.sweep({"success": False}).assert_not_called()

    def test_a_check_from_the_face_page_keeps_its_own_message(self):
        from whatsapp.verification_web import ACTION_TYPE, FACE_PENDING

        PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type=ACTION_TYPE, state=FACE_PENDING,
            payload={"tier": 2}, expires_at=timezone.now())
        self.pending(25, marker=False)
        self.sweep(TIER_1).assert_not_called()
        self.cta.assert_not_called()
        self.reply.assert_not_called()


class LateAnswerTests(_Base):
    """The bank answered after the customer was told the check is on its way."""

    PENDING = {"success": False, "pending": True}
    REFUSED = {"success": False, "pending": False, "http_status": 400, "message": "NIN does not match BVN"}

    def late(self, answer, bank=TIER_1, *, resend=False):
        requests = []

        def upgrade(*_args, late, **_kwargs):
            requests.append(late)
            return self.PENDING

        photo = type("Photo", (), {"bank_base64": lambda self: "x"})()
        with patch.object(views.wema_provider, "upgrade_tier2", side_effect=upgrade), \
                patch.object(views.wema_provider, "get_kyc_status", return_value=bank), \
                patch.object(views, "partnership_new_business_allowed", return_value=True), \
                patch.object(views, "_wema_funding_enabled", return_value=True), \
                patch("accounts.views.send_tier3_address", return_value=(True, "processing", "")), \
                self.captureOnCommitCallbacks(execute=True):
            for _ in range(2 if resend else 1):
                views.upgrade_wema_identity(self.user, {"bvn": BVN, "nin": NIN, "at_signup": True},
                                            checked=photo)
            self.assertTrue(requests[0].recorded.is_set())
            with self.assertLogs("wallet", "INFO") as logs:
                requests[0].record(answer)
        self.logs = "\n".join(logs.output)
        self.user.refresh_from_db()

    def test_a_yes_applies_tier_2_with_the_nin(self):
        self.late({"success": True, "pending": False}, TIER_2)
        self.assertEqual((self.user.tier, self.user.face_verified, self.user.nin_verified), (2, True, True))
        self.cta.assert_not_called()

    def test_a_no_is_recorded_told_and_logged_with_the_reason(self):
        self.late(self.REFUSED)
        self.assertEqual(self.user.tier2_review, "rejected")
        self.assertFalse(views.tier2_face_pending(self.user))
        self.cta.assert_called_once()
        self.assertIn("outcome=refused http_status=400 message='NIN does not match BVN'", self.logs)
        self.assertNotIn(NIN, self.logs)
        self.assertNotIn(BVN, self.logs)

    def test_a_no_for_an_account_already_on_tier_2_is_a_yes(self):
        self.late(self.REFUSED, TIER_2)
        self.assertTrue(self.user.face_verified)
        self.cta.assert_not_called()

    def test_no_answer_or_a_gateway_error_changes_nothing(self):
        for answer in (self.PENDING, {"success": False, "pending": False,
                                      "diagnostic": {"error_type": "HTTPError", "http_status": 504}}):
            with self.subTest(answer=answer):
                self.late(answer)
                self.assertEqual(self.user.tier2_review, "pending")
                self.assertTrue(views.tier2_face_pending(self.user))
        self.cta.assert_not_called()

    def test_an_old_no_does_not_touch_a_newer_request(self):
        self.late(self.REFUSED, resend=True)
        self.assertEqual(self.user.tier2_review, "pending")
        self.cta.assert_not_called()


@override_settings(PAYMENT_PROVIDER="wema")
class FacePageTests(_Base):
    """A check sent from the WhatsApp face page that the bank accepted and then
    said nothing about. The customer heard nothing at all (28 Dec 2026)."""

    TAKEN = {"success": True, "raw": {}}

    def page(self, **kw):
        from whatsapp.verification_web import ACTION_TYPE, FACE_PENDING

        return PendingAction.objects.create(**{
            "user": self.user, "msisdn": MSISDN, "action_type": ACTION_TYPE, "state": FACE_PENDING,
            "payload": {"tier": 2}, "expires_at": timezone.now(), **kw})

    def worker(self, hours, bank=TIER_1):
        """One pass of the worker, this many hours after the check was sent."""
        from whatsapp.verification_web import check_sent_tier2, notify_face_results

        with later(hours), patch.object(views.wema_provider, "get_kyc_status", return_value=bank) as read, \
                patch("accounts.views.send_tier3_address", return_value=(True, "processing", "")), \
                self.captureOnCommitCallbacks(execute=True):
            notify_face_results()
            check_sent_tier2()
        self.user.refresh_from_db()
        return read

    def told(self):
        """Everything the customer was sent."""
        return ([c.args[1] for c in (*self.reply.call_args_list, *self.cta.call_args_list)]
                + [c.args[2][0] for c in self.template.call_args_list])

    def test_a_day_without_an_answer_is_told_once_as_ongoing(self):
        self.page()
        self.send(self.TAKEN, at_signup=False)
        for hours in (0.1, 6, 12, 23.9):
            self.worker(hours)
        self.assertEqual(self.told(), [])
        for hours in (24.5, 26, 30, 47, 60):
            self.worker(hours)
        self.assertEqual(len(self.told()), 1)
        self.assertIn("Tier 2 verification is ongoing", self.told()[0])
        self.cta.assert_not_called()

    def test_reading_the_bank_never_makes_the_wait_longer(self):
        self.page()
        self.send(self.TAKEN, at_signup=False)
        self.worker(23)
        with later(24.1):
            self.assertFalse(views.tier2_face_pending(self.user))
            # Nor does a read once it is over (Verify in the app, a tap in the chat).
            with patch.object(views.wema_provider, "get_kyc_status", return_value=TIER_1):
                self.assertEqual(views.confirm_wema_tier2(self.user).status_code, 202)
            self.assertFalse(views.tier2_face_pending(self.user))

    def test_a_new_request_gets_its_own_day(self):
        self.send(self.TAKEN, at_signup=False)
        with later(20):
            self.send(self.TAKEN, at_signup=False)
        with later(30):
            self.assertTrue(views.tier2_face_pending(self.user))

    def test_a_request_the_bank_took_replaces_an_earlier_refusal(self):
        from accounts.views import tier2_claim_state

        for at_signup in (False, True):
            with self.subTest(at_signup=at_signup):
                refused = timezone.now() - timedelta(days=3)
                User.objects.filter(pk=self.user.pk).update(
                    tier2_review="rejected", tier2_review_at=refused)
                self.user.refresh_from_db()
                self.assertIn(self.send(self.TAKEN, at_signup=at_signup).status_code, (200, 202))
                self.user.refresh_from_db()
                self.assertEqual(self.user.tier2_review, "pending")
                self.assertGreater(self.user.tier2_review_at, refused)
                self.assertEqual(tier2_claim_state(self.user), "processing")

    def test_a_worker_that_was_down_for_a_day_still_tells_them(self):
        self.page()
        self.send(self.TAKEN, at_signup=False)
        self.worker(40)
        self.assertEqual(len(self.told()), 1)

    def test_nor_does_a_longer_stop_lose_them(self):
        self.page()
        self.send(self.TAKEN, at_signup=False)
        self.worker(60)
        self.assertEqual(len(self.told()), 1)

    def test_a_lost_marker_is_not_a_refusal(self):
        self.page()
        self.send(self.TAKEN, at_signup=False)
        cache.clear()
        self.worker(3)
        self.assertEqual(self.told(), [])
        self.worker(24.5)
        self.assertEqual(len(self.told()), 1)
        self.assertIn("ongoing", self.told()[0])

    def test_a_check_sent_before_this_change_is_told_too(self):
        """The bank took it, and nothing was marked on the account."""
        self.page()
        views._tier2_pending(self.user)
        self.assertEqual(self.user.tier2_review, "")
        self.worker(24.5)
        self.worker(26)
        self.assertEqual(len(self.told()), 1)
        self.assertEqual(self.user.tier2_review, "pending")

    def test_a_yes_after_that_applies_without_a_message(self):
        self.page()
        self.send(self.TAKEN, at_signup=False)
        self.worker(24.5)
        self.worker(70, TIER_2)
        self.assertEqual((self.user.tier, self.user.face_verified), (2, True))
        self.assertEqual(len(self.told()), 1)

    def test_a_yes_within_the_day_still_says_complete(self):
        self.page()
        self.send(self.TAKEN, at_signup=False)
        self.worker(5, TIER_2)
        self.assertEqual(len(self.told()), 1)
        self.assertIn("Tier 2 verification complete", self.told()[0])

    def test_a_refusal_is_said_once_and_the_next_check_starts_clean(self):
        """Told it was not confirmed, the customer can send it again at once,
        and that one is followed like any other."""
        self.page()
        self.send(self.TAKEN, at_signup=False)
        with patch.object(views.wema_provider, "holder_name_mismatch", return_value=True):
            self.worker(1, TIER_2)
        self.assertEqual(len(self.told()), 1)
        self.assertIn("wasn't confirmed", self.told()[0])
        self.assertEqual(self.user.tier2_review, "rejected")
        self.worker(30)
        self.assertEqual(len(self.told()), 1)

        self.page()
        self.send(self.TAKEN, at_signup=False)
        self.worker(24.5)
        self.assertEqual(len(self.told()), 2)
        self.assertIn("ongoing", self.told()[1])

    def test_a_refusal_the_worker_was_late_for_is_not_called_ongoing(self):
        self.page()
        self.send(self.TAKEN, at_signup=False)
        views._set_tier2_review(self.user, "rejected")
        self.worker(30)
        self.assertEqual(len(self.told()), 1)
        self.assertIn("wasn't confirmed", self.told()[0])

    def test_a_customer_already_told_it_failed_hears_nothing_more(self):
        """The old sweep called a lost marker a failure. No second message."""
        from whatsapp.verification_web import FACE_FAILED

        self.page(state=FACE_FAILED, payload={"tier": 2, "face_notified": "failed"})
        with later(0.2):                            # the photo, 12 minutes after the link
            views._set_tier2_review(self.user, "pending")
        for hours in (24.5, 26, 100, 168.1):
            self.worker(hours)
        self.assertEqual(self.told(), [])

    def test_a_yes_the_app_recorded_meanwhile_is_not_a_refusal(self):
        from whatsapp.verification_web import notify_face_results

        self.page()
        self.send(self.TAKEN, at_signup=False)

        def the_app_asks_first(_user):
            """Another request read the bank between the sweep's two looks."""
            User.objects.filter(pk=self.user.pk).update(face_verified=True, tier=2, tier2_review="")
            cache.delete(views._TIER2_PENDING_KEY.format(self.user.pk))
            return False

        with patch("wallet.views.refresh_tier2_face", side_effect=the_app_asks_first):
            notify_face_results()
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier2_review, "")
        self.assertEqual(len(self.told()), 1)
        self.assertIn("Tier 2 verification complete", self.told()[0])


class SweepPlacesTests(_Base):
    """Only so many are looked at each pass. Those with nothing owed yet, and those
    already told, must not keep the others waiting."""

    def silent(self, number, hours):
        user, _ = make_user(number, f"{number}@example.test", identity_verified=False)
        User.objects.filter(pk=user.pk).update(
            bvn_verified=True, tier=1, tier2_review="pending",
            tier2_review_at=timezone.now() - timedelta(hours=hours))
        Wallet.objects.filter(user=user).update(account_number=f"01{number[-8:]}")
        return user

    def test_young_and_told_checks_do_not_take_the_places_of_one_that_is_owed(self):
        from whatsapp.verification_web import check_sent_tier2

        from wallet.notices import queue_tier2_no_answer

        self.silent("08030000801", 1)
        queue_tier2_no_answer(self.silent("08030000802", 30))
        owed = self.silent("08030000803", 60)
        with patch.object(views.wema_provider, "get_kyc_status", return_value=TIER_1):
            check_sent_tier2(limit=1)
        self.assertTrue(CustomerNotice.objects.filter(user=owed).exists())

    def test_the_bank_is_asked_only_so_often_in_one_pass(self):
        from whatsapp.verification_web import check_sent_tier2

        for i in range(4):
            self.silent(f"0803000081{i}", 40 + i)
        with patch.object(views.wema_provider, "get_kyc_status", return_value=TIER_1) as asked:
            check_sent_tier2(limit=2)
            self.assertEqual(asked.call_count, 2)
            check_sent_tier2(limit=2)       # those two wait an hour; the others are next
            self.assertEqual(asked.call_count, 4)

    def test_already_notified_customers_beyond_first_page_are_rechecked(self):
        from whatsapp.verification_web import check_sent_tier2
        from wallet.notices import queue_tier2_no_answer

        for i in range(5):
            queue_tier2_no_answer(self.silent(f"0803000090{i}", 48 + i))
        with patch.object(views.wema_provider, "get_kyc_status", return_value=TIER_1) as bank:
            for _ in range(3):
                check_sent_tier2(limit=2)
        self.assertEqual({call.args[0] for call in bank.call_args_list},
                         {f"013000090{i}" for i in range(5)})
        self.assertEqual(bank.call_count, 5)

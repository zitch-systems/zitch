"""6 Dec 2026, a customer's first run through the sign-up link.

* The link button went out while the sign-up form was still open, so it sat
  above the form's own reply and the chat looked silent. The same button is
  sent again once the form closes.
* A TLS error on the way to the bank was recorded as the bank refusing Tier 2,
  and Tier 3 was then sent for a customer the bank had no Tier 2 record of
  ("Customer record not found"). An unreachable bank is now not a refusal; the
  page keeps the photos to send again, and Tier 3 waits for a Tier 2 that
  reached the bank.
* Reply 8 showed only ✅ or ⬜ per tier. Each tier now says where it stands,
  and the tiers the bank confirmed are applied.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.test import TestCase
from django.utils import timezone

from wallet.services import get_or_create_wallet

from . import router, signup_web
from .jobs import process_inbound_message
from .models import WaMessageLog
from .test_signup_web import ADDRESS, BVN, MSISDN, NIN, _LinkBase

User = get_user_model()


def _bank(status, **body):
    return JsonResponse(body, status=status)


class FollowUpTests(_LinkBase):

    def flow_reply(self):
        """The form's "finished" message, as the webhook queues it."""
        from .jobs import enqueue_inbound

        row, _ = enqueue_inbound(message_id=f"wamid.{WaMessageLog.objects.count()}",
                                 msisdn=MSISDN, logged_text="[flow completed]",
                                 payload={"is_text": False, "body": "", "flow_reply": True})
        process_inbound_message(row.pk)

    def test_the_button_is_sent_again_under_the_closed_form_with_the_same_link(self):
        self.cta.reset_mock()
        self.flow_reply()
        self.cta.assert_called_once()
        msisdn, body, url = self.cta.call_args.args[:3]
        self.assertEqual(msisdn, MSISDN)
        self.assertEqual(body, "Tap Continue to finish setting up your account.")
        self.assertTrue(url.endswith(self.path))           # the same link, not a new one
        self.assertEqual(self.action().state, signup_web.OPEN)

    def test_only_once(self):
        self.cta.reset_mock()
        self.flow_reply()
        self.flow_reply()
        self.cta.assert_called_once()

    def test_not_when_the_page_is_already_open(self):
        self.post("status")                                 # the page holds the link
        self.cta.reset_mock()
        self.flow_reply()
        self.cta.assert_not_called()

    def test_a_payment_form_closing_sends_nothing(self):
        PendingAction = self.action().__class__
        PendingAction.objects.filter(action_type=signup_web.ACTION_TYPE).update(
            created=timezone.now() - timezone.timedelta(hours=1))
        self.cta.reset_mock()
        self.flow_reply()
        self.cta.assert_not_called()


class BankUnreachableTests(_LinkBase):

    def test_an_unreachable_bank_keeps_the_photos_and_marks_nothing(self):
        self.verified()
        self.upgrade.return_value = _bank(503, success=False, code="bank_unavailable",
                                          message="We couldn't reach your bank just now.")
        answer = self.face()
        self.assertEqual((answer.status_code, answer.json()["status"]), (503, "bank"))
        self.assertIn("Try again", answer.json()["message"])
        payload = self.action().payload
        self.assertNotIn("t2", payload)                      # not sent, not refused
        self.assertIn("bvn_sealed", payload)                 # kept for the next try
        self.assertEqual(int(payload.get("face_fails") or 0), 0)
        # Try again sends the same request, and this time it reaches the bank.
        self.upgrade.return_value = _bank(200, success=True, sent=True, tier2_state="pending", tier=1)
        self.assertEqual(self.face().json()["status"], "done")
        self.assertEqual(self.upgrade.call_count, 2)

    def test_tier_3_waits_for_a_tier_2_the_bank_has(self):
        self.verified()
        self.upgrade.return_value = _bank(200, success=True, sent=True, tier2_state="rejected", tier=1)
        self.face()
        self.assertEqual(self.post("address", **ADDRESS).json()["state"]["stage"], "pin")
        self.tier3.assert_not_called()
        self.user.refresh_from_db()
        self.assertEqual(self.user.address, "12 Allen Avenue, Ikeja, Lagos")

    def refuse_address(self, **fields):
        self.verified()
        self.upgrade.return_value = _bank(200, success=True, sent=True, tier2_state="pending", tier=1)
        self.face()
        User.objects.filter(pk=self.user.pk).update(tier3_review_at=timezone.now(), **fields)
        self.tier3.return_value = (True, "not_confirmed", "x")
        with patch("wallet.notices.queue_tier3_refused") as queued:
            self.assertEqual(self.post("address", **ADDRESS).json()["state"]["stage"], "pin")
        return queued

    def test_a_refused_address_is_told_in_the_chat(self):
        self.refuse_address(face_verified=True).assert_called_once()

    def test_an_address_refused_before_tier_2_is_not_blamed_on_the_customer(self):
        """The bank refuses any address without Tier 2; it goes again after."""
        self.refuse_address().assert_not_called()

    def test_the_page_handles_the_bank_answer(self):
        page = self.tap().content.decode()
        self.assertIn("data.status === 'bank'", page)


class UpgradeServiceTests(TestCase):
    """wallet.views.upgrade_wema_identity tells an outage from a refusal."""

    def setUp(self):
        self.user = User.objects.create(username="t2", phone="08011112299", phone_verified=True,
                                        tier=1)
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0123456789"
        wallet.save()

    def call(self, provider_result):
        from wallet import views

        photo = type("Photo", (), {"bank_base64": lambda self: "x"})()
        with patch.object(views.wema_provider, "upgrade_tier2", return_value=provider_result), \
                patch.object(views, "_identity_owned_by_another_user", return_value=False), \
                patch.object(views, "partnership_new_business_allowed", return_value=True), \
                patch.object(views, "_wema_funding_enabled", return_value=True):
            return views.upgrade_wema_identity(self.user, {"bvn": BVN, "nin": NIN, "at_signup": True},
                                               checked=photo)

    def test_a_tls_error_is_not_a_refusal(self):
        response = self.call({"success": False, "pending": False,
                              "message": "Bank gateway is temporarily unavailable",
                              "diagnostic": {"error_type": "SSLError"}})
        self.assertEqual(response.status_code, 503)
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier2_review, "")

    def test_the_banks_own_answer_is_still_a_refusal(self):
        response = self.call({"success": False, "http_status": 400, "message": "NIN mismatch"})
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier2_review, "rejected")

    def test_the_never_reached_rule(self):
        from wallet.views import _never_reached_bank

        self.assertTrue(_never_reached_bank({"diagnostic": {"error_type": "ConnectionError"}}))
        self.assertTrue(_never_reached_bank({"diagnostic": {"error_type": "HTTPError",
                                                            "http_status": 502}}))
        self.assertFalse(_never_reached_bank({"pending": True,
                                              "diagnostic": {"error_type": "ReadTimeout"}}))
        self.assertFalse(_never_reached_bank({"diagnostic": {"error_type": "HTTPError",
                                                             "http_status": 400}}))
        self.assertFalse(_never_reached_bank({"success": False, "message": "refused"}))


class TierCardTests(TestCase):

    def setUp(self):
        self.user = User.objects.create(username="card", phone="08011112288", phone_verified=True,
                                        bvn_verified=True, tier=1, address="5 Ojo Road, Ojo, Lagos")

    def lines(self):
        return router._tier_ladder_lines(self.user)  # noqa: SLF001

    def test_each_tier_says_where_it_stands(self):
        lines = self.lines()
        self.assertIn("✅ Tier 1 · Phone number and BVN or NIN\n      _Verified · up to", lines)
        self.assertIn("⬜ Tier 2 · BVN, NIN and face check\n      _Not started · up to", lines)
        self.assertIn("⬜ Tier 3 · Address (saved: Ojo, Lagos)\n      _Address saved, not sent yet",
                      lines)
        self.assertNotIn("Ojo Road", lines)

    def test_with_the_bank_and_refused(self):
        now = timezone.now()
        self.user.tier2_review, self.user.tier2_review_at = "pending", now
        self.user.tier3_review, self.user.tier3_review_at = "rejected", now
        lines = self.lines()
        self.assertIn("⏳ Tier 2 · BVN, NIN and face check\n      _Verification ongoing · up to", lines)
        self.assertIn("❌ Tier 3 · Address (saved: Ojo, Lagos)\n      _Not approved", lines)

    def test_a_verified_address_is_not_repeated(self):
        self.user.address_verified = True
        lines = self.lines()
        self.assertIn("✅ Tier 3 · Address\n      _Verified", lines)
        self.assertNotIn("Ojo", lines)

    def test_reply_8_shows_a_bank_confirmed_tier_as_verified_and_applies_it_on_the_tap(self):
        """Zitch's own limit (17 Nov 2026) still applies a confirmed tier only on the tap."""
        User.objects.filter(pk=self.user.pk).update(face_verified=True, nin_verified=True)
        self.user.refresh_from_db()
        with patch("whatsapp.router.reply_buttons") as buttons, \
                patch("whatsapp.router.reply") as reply, \
                patch("wallet.views.refresh_tier2_face"), \
                patch("whatsapp.router._kyc_outstanding", return_value=[]):
            router._offer_tier_upgrade(self.user, MSISDN)  # noqa: SLF001
        self.user.refresh_from_db()
        self.assertEqual(self.user.tier, 1, "nothing applies before the tap")
        sent = (buttons.call_args or reply.call_args).args[1]
        self.assertIn("✅ Tier 2 · BVN, NIN and face check\n      _Verified · tap Upgrade to turn it on",
                      sent)

    def test_reply_8_with_tier_2_at_the_bank_says_ongoing(self):
        User.objects.filter(pk=self.user.pk).update(tier2_review="pending",
                                                    tier2_review_at=timezone.now())
        self.user.refresh_from_db()
        with patch("whatsapp.router.reply_buttons") as buttons, \
                patch("whatsapp.router.reply") as reply, \
                patch("wallet.views.refresh_tier2_face"), \
                patch("whatsapp.router._kyc_outstanding", return_value=[]):
            router._offer_tier_upgrade(self.user, MSISDN)  # noqa: SLF001
        sent = (buttons.call_args or reply.call_args).args[1]
        self.assertIn("⏳ Tier 2 · BVN, NIN and face check\n      _Verification ongoing · up to", sent)

"""Regression tests for WhatsApp signup identity and channel sign-in."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from wallet.models import WemaProvisioningAttempt
from whatsapp import router
from whatsapp.flows import (
    FLOW_PHONE_STATE,
    FLOW_SIGNUP_STATE,
    handle_flow_request,
    sign_onboarding_token,
)
from whatsapp.models import WaOnboarding, WhatsAppLink
from whatsapp.router import _handle_unlinked


MSISDN = "2348099990001"
LOCAL = "08099990001"


class SignupSessionHardeningTests(TestCase):
    def test_each_valid_flow_exchange_refreshes_the_signup_deadline(self):
        ob = WaOnboarding.objects.create(
            msisdn=MSISDN,
            step=FLOW_SIGNUP_STATE,
            payload={},
            expires_at=timezone.now() + timedelta(seconds=30),
        )
        before = ob.expires_at
        response = handle_flow_request({
            "action": "data_exchange",
            "flow_token": sign_onboarding_token(ob),
            "data": {
                "first_name": "Ngozi",
                "last_name": "Ade",
                "email": "ngozi@example.com",
            },
        })
        self.assertEqual(response["screen"], "SIGNUP_PHONE")
        ob.refresh_from_db()
        self.assertGreater(ob.expires_at, before + timedelta(minutes=10))


@override_settings(RATELIMIT_ENABLE=True, OTP_DAILY_CODE_LIMIT=2, SIGNUP_SMS_HOURLY_LIMIT=3)
class SignupCodeCapTests(TestCase):
    """The app caps sign-up codes per number and across everyone; WhatsApp did not.

    "Cancel" and "Create account" start a sign-up afresh, with its ten-minute lock and
    its resends forgotten, so each round sent another SMS to any number typed, paid for
    by Zitch, with three more guesses at the code."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.enterContext(patch.object(router, "sms_live", return_value=True))
        self.sms = self.enterContext(patch.object(router, "send_sms", return_value={"success": True}))

    def sign_up(self, phone, chat=MSISDN):
        router.handle_inbound(chat, "cancel")
        ob = WaOnboarding.objects.create(
            msisdn=chat, step=FLOW_PHONE_STATE, expires_at=timezone.now() + timedelta(minutes=15),
            payload={"first_name": "Ngozi", "last_name": "Ade", "email": "ngozi@example.com"})
        return handle_flow_request({"action": "data_exchange",
                                    "flow_token": sign_onboarding_token(ob), "data": {"phone": phone}})

    def test_starting_again_does_not_earn_one_number_more_codes(self):
        for chat in (MSISDN, MSISDN, MSISDN, "2348099990002", "2348099990003"):
            answer = self.sign_up("08077770009", chat)
        self.assertEqual(self.sms.call_count, 2)
        self.assertEqual(answer["screen"], "SIGNUP_PHONE")
        self.assertIn("couldn't send an SMS", answer["data"]["error"])
        self.assertEqual(self.sign_up("08077770010")["screen"], "SIGNUP_PHONE_CODE")

    def test_codes_to_many_numbers_draw_on_the_apps_hourly_budget(self):
        for index in range(6):
            self.sign_up(f"0807777002{index}")
        self.assertEqual(self.sms.call_count, 3)

    def test_guesses_sent_together_do_not_share_an_attempt(self):
        self.sign_up("08077770009")
        code = self.sms.call_args[0][1].split("Zitch: ")[1][:6]
        wrong = "000000" if code != "000000" else "111111"
        together = [WaOnboarding.objects.get(msisdn=MSISDN) for _ in range(4)]
        said = [router.check_onboarding_phone_code(request, guess)[0]
                for request, guess in zip(together, (wrong, wrong, wrong, code))]
        self.assertEqual(said, ["retry", "retry", "locked", "locked"])
        self.assertFalse(WaOnboarding.objects.get(msisdn=MSISDN).payload.get("phone_verified_flow"))

    def test_the_identity_steps_phone_code_stops_for_the_day_too(self):
        user = User.objects.create(username=LOCAL, phone=LOCAL, first_name="Ngozi")
        WhatsAppLink.objects.create(user=user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        for said in ("8", "resend", "resend", "resend"):
            router.handle_inbound(MSISDN, said)
        self.assertEqual(self.sms.call_count, 2)


@override_settings(RATELIMIT_ENABLE=True)
class BankCodeCapTests(TestCase):
    """The sign-up page asks the bank for 8 codes and 5 resends a day, so "a link cannot
    be used to hammer the bank". Typing asked as often as it liked, and each is an SMS to
    the phone on somebody's BVN."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create(username=LOCAL, phone=LOCAL, email="ngozi@example.com",
                                        first_name="Ngozi", last_name="Ade")
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        for target in ("wallet.views._wema_funding_enabled",
                       "wallet.views.partnership_new_business_allowed",
                       "utility.providers.partnership_new_business_allowed"):
            self.enterContext(patch(target, return_value=True))
        self.starts = self.enterContext(patch.object(
            router.wema_provider, "create_wallet_request",
            side_effect=lambda *a, **k: {"success": True, "tracking_id": f"T-{self.starts.call_count}"}))
        self.resends = self.enterContext(patch.object(
            router.wema_provider, "resend_wallet_otp", return_value={"success": True}))
        self.said = self.enterContext(patch.object(router, "reply"))

    def say(self, *texts):
        for text in texts:
            router.handle_inbound(MSISDN, text)
        return self.said.call_args.args[1]

    def test_resend_and_asking_for_the_account_again(self):
        self.say("6", "1", "1", "22345678901")
        self.assertEqual(self.starts.call_count, 1)
        last = self.say(*["resend"] * 8)
        self.assertEqual(self.resends.call_count, 5)
        self.assertIn("Too many tries for today", last)
        last = self.say("cancel", "6")                  # resumes the same attempt, and resent it
        self.assertEqual(self.resends.call_count, 5)
        self.assertIn("Use the existing", last)

    def test_one_bvn_after_another(self):
        for index in range(12):
            last = self.say("cancel", "6", "1", "1", f"223456789{index:02d}")
            WemaProvisioningAttempt.objects.update(expires_at=timezone.now())
        self.assertEqual(self.starts.call_count, 8)
        self.assertIn("Too many tries for today", last)

    def test_the_bank_not_answering_is_not_the_customers_try(self):
        sends = self.starts.side_effect
        self.starts.side_effect = lambda *a, **k: {
            "success": False, "transient": True, "message": "Bank gateway is temporarily unavailable"}
        for _ in range(10):
            last = self.say("cancel", "6", "1", "1", "22345678901")
            self.assertIn("temporarily unavailable", last)
        self.starts.side_effect = sends
        self.say("cancel", "6", "1", "1", "22345678901")
        self.assertTrue(WemaProvisioningAttempt.objects.filter(user=self.user).exists())

    def test_an_outage_is_not_a_way_to_hammer_the_bank(self):
        self.starts.side_effect = lambda *a, **k: {
            "success": False, "transient": True, "message": "Bank gateway is temporarily unavailable"}
        for _ in range(35):
            last = self.say("cancel", "6", "1", "1", "22345678901")
        self.assertEqual(self.starts.call_count, 28)
        self.assertIn("Too many tries for today", last)

    def test_a_resend_the_bank_did_not_make_is_not_counted(self):
        self.say("6", "1", "1", "22345678901")
        self.resends.return_value = {"success": False, "message": "Bank gateway is temporarily unavailable"}
        self.assertNotIn("Too many tries", self.say(*["resend"] * 8))
        self.assertEqual(self.resends.call_count, 8)


class WhatsAppSigninHardeningTests(TestCase):
    def test_relinking_retires_the_previous_active_phone(self):
        user = User.objects.create(
            username=LOCAL,
            phone=LOCAL,
            email="ngozi@example.com",
            first_name="Ngozi",
        )
        old = WhatsAppLink.objects.create(
            user=user,
            wa_msisdn="2348088880001",
            status=WhatsAppLink.ACTIVE,
            linked_at=timezone.now(),
        )
        from whatsapp.auth_proof import credentials
        from whatsapp.linking import issue_link
        pending = issue_link(user, credentials(user))
        # Formatting separators remain accepted when a customer pastes a code.
        formatted = pending.link_code[:32] + "-" + pending.link_code[32:]
        with patch("whatsapp.router.reply"), patch("whatsapp.router.send_menu"):
            _handle_unlinked(MSISDN, "LINK " + formatted)

        pending.refresh_from_db()
        self.assertEqual(pending.status, WhatsAppLink.ACTIVE)
        self.assertEqual(pending.wa_msisdn, MSISDN)
        self.assertEqual(pending.link_code, "")
        self.assertFalse(WhatsAppLink.objects.filter(pk=old.pk).exists())

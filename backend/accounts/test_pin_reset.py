"""The app's forgot-PIN reset: the account password alone must not replace an
existing transaction PIN.

While the new-device face check is suspended a stolen password buys a session on
any device, so the password cannot also be the thing that replaces the PIN that
gates money. Replacing an existing PIN without the old one needs the password AND
a one-time code sent by SMS to the account's verified phone.
"""
import json
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from accounts.models import OTP, AccessToken, User
from accounts.pin_reset import PIN_RESET_CODE_MAX_ATTEMPTS, PIN_RESET_SMS_PER_HOUR

PASSWORD = "Correct#pass1"


class AppPinResetTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.user = User.objects.create_user(
            username="08070000101", phone="08070000101", email="owner@zitch.test",
            password=PASSWORD, phone_verified=True, email_verified=True,
        )
        self.user.set_transaction_pin("482613")
        self.user.save()
        self.token = AccessToken.issue(self.user).key
        self.sms = []

    def post(self, path, **data):
        res = self.client.post(path, data=json.dumps({"access_token": self.token, **data}),
                               content_type="application/json")
        return res, res.json()

    def start(self, code="246813"):
        def capture(phone, text):
            self.sms.append((phone, text))
            return {"success": True}

        with patch("accounts.views._otp_code", return_value=code), \
                patch("accounts.views.send_sms", side_effect=capture):
            return self.post("/api/pin/reset/start/")

    def reset(self, pin="739251", password=PASSWORD, code="246813"):
        return self.post("/api/set-transaction-pin/", pin=pin, password=password,
                         reset_code=code)

    def pin_is(self, pin):
        self.user.refresh_from_db()
        return self.user.check_transaction_pin(pin)

    # -- the defect ---------------------------------------------------------
    def test_password_alone_no_longer_replaces_an_existing_pin(self):
        res, body = self.post("/api/set-transaction-pin/", pin="739251", password=PASSWORD)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(body["code"], "pin_reset_code_required")
        self.assertTrue(self.pin_is("482613"))

    def test_an_old_client_does_not_spend_a_password_guess(self):
        # The code's absence is refused before the password is looked at, so an
        # old app (or an attacker probing) gets no password oracle here.
        with patch("accounts.views._session_password_check") as check:
            self.post("/api/set-transaction-pin/", pin="739251", password="wrong")
        check.assert_not_called()

    def test_first_pin_still_needs_only_the_session(self):
        fresh = User.objects.create_user(username="08070000102", phone="08070000102",
                                         password=PASSWORD, phone_verified=True)
        token = AccessToken.issue(fresh).key
        res = self.client.post("/api/set-transaction-pin/",
                               data=json.dumps({"access_token": token, "pin": "739251"}),
                               content_type="application/json")
        self.assertEqual(res.status_code, 200)
        fresh.refresh_from_db()
        self.assertTrue(fresh.check_transaction_pin("739251"))

    # -- step one: the code -------------------------------------------------
    def test_start_texts_a_code_to_the_verified_phone(self):
        res, body = self.start()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertEqual(body["phone_hint"], "•••••0101")
        self.assertEqual(len(self.sms), 1)
        self.assertEqual(self.sms[0][0], "08070000101")
        self.assertIn("246813", self.sms[0][1])
        otp = OTP.objects.get(phone=self.user.phone, purpose=OTP.PIN_RESET)
        self.assertNotEqual(otp.code_hash, "246813")   # only the hash is stored

    def test_start_refuses_an_unverified_phone(self):
        User.objects.filter(pk=self.user.pk).update(phone_verified=False)
        res, body = self.start()
        self.assertEqual((res.status_code, body["code"]), (403, "pin_reset_unavailable"))
        self.assertEqual(self.sms, [])

    def test_start_without_a_pin_points_to_setting_one(self):
        User.objects.filter(pk=self.user.pk).update(transaction_pin="")
        res, body = self.start()
        self.assertEqual((res.status_code, body["code"]), (400, "no_pin"))
        self.assertEqual(self.sms, [])

    def test_start_respects_the_shared_resend_cooldown(self):
        # Any code issued to this phone moments ago (here a password reset code)
        # holds the next one back, exactly as for the other OTP purposes.
        OTP.issue(phone=self.user.phone, code="111111", purpose=OTP.RESET)
        res, body = self.start()
        self.assertEqual((res.status_code, body["code"]), (429, "otp_cooldown"))
        self.assertEqual(self.sms, [])

    @override_settings(OTP_DAILY_CODE_LIMIT=2)
    def test_start_counts_toward_the_daily_code_allowance(self):
        for _ in range(2):
            otp = OTP.issue(phone=self.user.phone, code="111111", purpose=OTP.PIN_RESET)
            OTP.objects.filter(pk=otp.pk).update(created=otp.created - timedelta(minutes=5))
        res, body = self.start()
        self.assertEqual((res.status_code, body["code"]), (429, "otp_cooldown"))

    @override_settings(RATELIMIT_ENABLE=True)
    def test_start_shares_the_hourly_cap_with_the_whatsapp_reset(self):
        from whatsapp import router

        for _ in range(router.PIN_RESET_SMS_PER_HOUR):
            self.assertTrue(router._pin_reset_sms_allowed(self.user))
        self.assertEqual(router.PIN_RESET_SMS_PER_HOUR, PIN_RESET_SMS_PER_HOUR)
        res, body = self.start()
        self.assertEqual((res.status_code, body["code"]), (429, "otp_cooldown"))
        self.assertIn("several PIN reset codes", body["message"])
        self.assertEqual(self.sms, [])

    def test_a_failed_sms_burns_the_code(self):
        with patch("accounts.views.send_sms", return_value={"success": False}):
            res, body = self.post("/api/pin/reset/start/")
        self.assertEqual((res.status_code, body["code"]), (503, "sms_unavailable"))
        self.assertFalse(OTP.objects.filter(purpose=OTP.PIN_RESET, used=False).exists())

    # -- step two: code + password + new PIN ---------------------------------
    def test_password_and_code_replace_the_pin_and_email_the_owner(self):
        self.start()
        with patch("utility.providers.send_email", return_value={"success": True}) as mail, \
                self.captureOnCommitCallbacks(execute=True):
            res, body = self.reset()
        self.assertEqual(res.status_code, 200, body)
        self.assertTrue(self.pin_is("739251"))
        mail.assert_called_once()
        to, subject, text = mail.call_args[0][:3]
        self.assertEqual(to, "owner@zitch.test")
        self.assertEqual(subject, "Your Zitch PIN was changed")
        self.assertIn("changed in the Zitch app", text)
        self.assertNotIn("739251", text + str(mail.call_args))
        # The code is single use.
        res, body = self.reset(pin="852963")
        self.assertEqual((res.status_code, body["code"]), (403, "pin_reset_code_invalid"))
        self.assertTrue(self.pin_is("739251"))

    def test_an_unverified_email_gets_no_notice_but_the_reset_stands(self):
        User.objects.filter(pk=self.user.pk).update(email_verified=False)
        self.start()
        with patch("utility.providers.send_email") as mail, \
                self.captureOnCommitCallbacks(execute=True):
            res, _ = self.reset()
        self.assertEqual(res.status_code, 200)
        mail.assert_not_called()
        self.assertTrue(self.pin_is("739251"))

    def test_the_code_without_the_password_is_refused(self):
        self.start()
        res, body = self.post("/api/set-transaction-pin/", pin="739251", reset_code="246813")
        self.assertEqual((res.status_code, body["code"]), (403, "current_password_required"))
        self.assertTrue(self.pin_is("482613"))

    def test_a_wrong_password_does_not_spend_the_code(self):
        self.start()
        res, body = self.reset(password="wrong-password")
        self.assertEqual((res.status_code, body["code"]), (403, "invalid_password"))
        self.assertEqual(OTP.objects.get(purpose=OTP.PIN_RESET).attempts, 0)
        res, _ = self.reset()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(self.pin_is("739251"))

    def test_wrong_codes_have_a_small_attempt_limit(self):
        self.start()
        for i in range(PIN_RESET_CODE_MAX_ATTEMPTS - 1):
            res, body = self.reset(code="000000")
            self.assertEqual((res.status_code, body["code"]), (403, "pin_reset_code_invalid"))
            self.assertEqual(body["attempts_left"], PIN_RESET_CODE_MAX_ATTEMPTS - 1 - i)
        res, body = self.reset(code="000000")
        self.assertEqual((res.status_code, body["code"]), (429, "pin_reset_code_exhausted"))
        # Burned: even the right code no longer works.
        res, body = self.reset()
        self.assertEqual((res.status_code, body["code"]), (403, "pin_reset_code_invalid"))
        self.assertTrue(self.pin_is("482613"))

    def test_an_expired_code_is_refused(self):
        self.start()
        OTP.objects.filter(purpose=OTP.PIN_RESET).update(
            created=OTP.objects.get(purpose=OTP.PIN_RESET).created
            - timedelta(minutes=OTP.EXPIRY_MINUTES + 1))
        res, body = self.reset()
        self.assertEqual((res.status_code, body["code"]), (403, "pin_reset_code_expired"))
        self.assertTrue(self.pin_is("482613"))

    def test_only_the_newest_code_is_live(self):
        self.start(code="246813")
        OTP.objects.filter(purpose=OTP.PIN_RESET).update(
            created=OTP.objects.get(purpose=OTP.PIN_RESET).created - timedelta(minutes=1))
        self.start(code="975318")
        res, body = self.reset(code="246813")
        self.assertEqual(res.status_code, 403)
        res, _ = self.reset(code="975318")
        self.assertEqual(res.status_code, 200)

    def test_other_otp_purposes_do_not_unlock_a_pin_reset(self):
        # A password-reset or signup code to the same phone is not a PIN reset code.
        OTP.issue(phone=self.user.phone, code="246813", purpose=OTP.RESET)
        res, body = self.reset()
        self.assertEqual((res.status_code, body["code"]), (403, "pin_reset_code_invalid"))
        self.assertTrue(self.pin_is("482613"))

    # -- the change-PIN path is unchanged ---------------------------------
    def test_old_pin_change_still_works_without_a_code_or_email(self):
        with patch("utility.providers.send_email") as mail, \
                self.captureOnCommitCallbacks(execute=True):
            res, _ = self.post("/api/set-transaction-pin/", pin="739251", old_pin="482613")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(self.pin_is("739251"))
        mail.assert_not_called()

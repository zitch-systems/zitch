"""One-time codes use a light hash; PINs and passwords keep the slow one.

Making and checking a 6-digit SMS code cost about half a second each time, the
same as a password, on the pages customers wait for.
"""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import flows, router
from .auth_proof import hash_chat_code
from .models import PendingAction, WaOnboarding
from .test_flows import MSISDN, _make_user
from .test_signup_reopen import _ob

LIGHT = "pbkdf2_sha256$1000$"


class HashChatCodeTests(SimpleTestCase):

    def test_an_ordinary_password_check_reads_it(self):
        kept = hash_chat_code("482915")
        self.assertTrue(kept.startswith(LIGHT))
        self.assertTrue(check_password("482915", kept))
        self.assertFalse(check_password("482916", kept))
        self.assertNotIn("482915", kept)

    def test_two_codes_with_the_same_digits_are_kept_differently(self):
        # kyc_flow_identity_otp tells a replaced code by its stored value.
        self.assertNotEqual(hash_chat_code("482915"), hash_chat_code("482915"))

    @override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
    def test_a_deploy_without_that_hasher_keeps_the_ordinary_hash(self):
        kept = hash_chat_code("482915")
        self.assertTrue(kept.startswith("md5$"))
        self.assertTrue(check_password("482915", kept))


@override_settings(WHATSAPP_FLOW={"RESULT_SCREEN": True})
class EveryChatCodeTests(TestCase):

    def setUp(self):
        cache.clear()
        self.enterContext(patch("whatsapp.router.reply"))
        self.enterContext(patch("whatsapp.router.send_sms", return_value={"success": True}))
        self.enterContext(patch("whatsapp.router.sms_live", return_value=True))
        self.enterContext(patch("whatsapp.router.flows_live", return_value=True))
        self.enterContext(patch("whatsapp.router.send_flow", return_value={"success": True}))

    def test_the_sign_up_sms_code(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE)
        self.assertTrue(router.send_onboarding_phone_code(ob))
        self.assertTrue(ob.payload["phone_code_hash"].startswith(LIGHT))

    def test_a_code_sent_by_the_release_before_still_works(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE, phone_code_hash=make_password("123456"),
                 phone_code_attempts=0,
                 phone_code_exp=(timezone.now() + timedelta(minutes=10)).isoformat())
        self.assertEqual(router.check_onboarding_phone_code(ob, "123456"), ("ok", ""))

    def test_three_wrong_codes_still_lock_the_phone_step(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE, phone_code_hash=hash_chat_code("123456"),
                 phone_code_attempts=0,
                 phone_code_exp=(timezone.now() + timedelta(minutes=10)).isoformat())
        said = [router.check_onboarding_phone_code(ob, "999999")[0] for _ in range(3)]
        self.assertEqual(said, ["retry", "retry", "locked"])
        self.assertEqual(router.check_onboarding_phone_code(ob, "123456")[0], "locked")

    def test_the_pin_reset_code(self):
        user = _make_user()
        with override_settings(TESTING=False, DEBUG=False):
            router._start_pin_reset(user, MSISDN)
        kept = PendingAction.objects.get(action_type="setpin").payload["pin_reset_otp_hash"]
        self.assertTrue(kept.startswith(LIGHT))

    def test_the_verification_codes(self):
        user = _make_user()
        pa = router._new_flow(user, MSISDN, "kyc", "phone", {})
        router._kyc_send_phone_code(pa, user, MSISDN)
        self.assertTrue(pa.payload["code_hash"].startswith(LIGHT))
        with patch("whatsapp.router.send_email", return_value={"success": True}):
            router._kyc_mail_code(pa, user)
        self.assertTrue(pa.payload["code_hash"].startswith(LIGHT))

    def test_the_bvn_and_nin_code(self):
        user = _make_user()
        type(user).objects.filter(pk=user.pk).update(bvn_verified=False, bvn_hash="h" * 64)
        user.refresh_from_db()
        pa = router._new_flow(user, MSISDN, "kyc", flows.FLOW_ID_STATE, {"id_kind": "bvn"})
        with override_settings(TESTING=False, DEBUG=False):
            self.assertIsNone(router._kyc_send_identity_otp(pa, user, "bvn", "08010000001"))
        self.assertTrue(pa.payload["id_otp_hash"].startswith(LIGHT))

    def test_the_sign_in_code(self):
        from .login_flow import start_login

        user = _make_user()
        with patch("whatsapp.providers.flows_live", return_value=True), \
                patch("whatsapp.providers.send_flow", return_value={"success": True}), \
                patch("whatsapp.login_flow.send_email", return_value={"success": True}):
            start_login(router._local_phone(user.phone).replace("0", "234", 1))
        self.assertTrue(WaOnboarding.objects.get().payload["code_hash"].startswith(LIGHT))

    def test_a_pin_never_uses_it(self):
        ob = _ob(flows.FLOW_VERIFY_PW_STATE)
        flows.keep_signup_secret(ob, {"pin": "482915"})
        kept = ob.payload["signup_pin_hash"]
        self.assertTrue(check_password("482915", kept))
        self.assertGreater(int(kept.split("$")[1]), 100_000)
        self.assertNotIn("482915", json.dumps(ob.payload))

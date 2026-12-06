"""A sign-in from a device the account has never used needs a face check first.

The password alone no longer opens a session on a new phone: the server answers
with a one-time challenge, and tokens are issued only after a Prembly face check
for that account passes. The check never upgrades anyone, the challenge is bound
to the device that signed in, and it can be used once. Provider traffic is mocked.
"""
from datetime import timedelta
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import (
    IdentityProof, KnownDevice, LoginChallenge, PremblyFaceSession, User, record_identity_proof,
)

CONFIG = {"API_KEY": "secret-test", "FACE_WIDGET_KEY": "public-test", "FACE_WIDGET_ID": "face-only",
          "FACE_SDK_ENABLED": True, "ORGANISATION_ID": "org-test"}
PASSWORD = "Test-only-password1!"
OLD, NEW = "device-old-0001", "device-new-0002"


@override_settings(PREMBLY=CONFIG, RATELIMIT_ENABLE=False, NEW_DEVICE_SIGNIN_FACE_CHECK=True)
class NewDeviceSigninTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="newdev", phone="08011112222", email="newdev@example.test", password=PASSWORD,
            email_verified=True, phone_verified=True, bvn_verified=True, tier=1)
        self.user.set_bvn("12345678901")
        self.user.save()
        record_identity_proof(self.user, "bvn", "12345678901", source=IdentityProof.WEMA_FACE)
        KnownDevice.objects.create(user=self.user, device_id=OLD)
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network")))

    def post(self, path, body, device=NEW):
        headers = {"HTTP_X_ZITCH_DEVICE": device} if device else {}
        return self.client.post(path, body, content_type="application/json", **headers)

    def signin(self, device=NEW):
        return self.post("/api/sigin/", {"email_or_phone": "08011112222", "password": PASSWORD}, device)

    def start(self, challenge, device=NEW, provider_id="sdk_login_12345"):
        response = Mock(status_code=201)
        response.json.return_value = {"status": True, "data": {"session": {"session_id": provider_id}}}
        with patch("utility.liveness.requests.post", return_value=response) as call:
            r = self.post("/api/signin/face/start/", {"challenge": challenge}, device)
        return r, call

    def attestation(self, purpose="login", passed=True, state=None):
        session = (PremblyFaceSession.objects.get(state=state) if state else
                   PremblyFaceSession.objects.get(user=self.user, purpose="login"))
        return {"status": True, "data": {"session_id": session.provider_session_id,
            "widget_config": {"id": "face-only", "enable_face_scan": True,
                "use_gesture_liveness": True, "metadata": {"image_comparison": True}},
            "status": "completed" if passed else "failed", "overall_result": "passed" if passed else "failed",
            "completed_at": timezone.now().isoformat(), "failure_reason": None,
            "metadata": {"zitch_action": str(session.state), "purpose": purpose},
            "verification_data": {"number": "12345678901"},
            "liveness": {"enabled": True, "status": "completed", "is_live": True,
                         "process_id": "live-provider-123", "error": None},
            "face_scan_result": {"comparison_result": [{"result": {
                "status": True, "response_code": "00", "confidence": 99.9}}]}}}

    def status(self, challenge, session, body, device=NEW):
        response = Mock(status_code=200)
        response.json.return_value = body
        with patch("utility.liveness.requests.get", return_value=response):
            return self.post("/api/signin/face/status/", {"challenge": challenge, "session": session}, device)

    def test_known_device_signs_in_as_before(self):
        r = self.signin(OLD)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["access_token"])

    def test_new_device_gets_a_challenge_and_no_tokens(self):
        body = self.signin().json()
        self.assertEqual(body["code"], "new_device_face_required")
        self.assertFalse(body.get("success"))
        self.assertNotIn("access_token", body)
        self.assertNotIn("refresh_token", body)
        self.assertTrue(body["challenge"])
        self.assertFalse(KnownDevice.objects.filter(user=self.user, device_id=NEW).exists())
        # only the hash is stored
        self.assertFalse(LoginChallenge.objects.filter(key=body["challenge"]).exists())

    def test_a_missing_device_header_is_a_new_device(self):
        self.assertEqual(self.signin(device=None).json()["code"], "new_device_face_required")

    def test_passing_the_face_check_signs_in_remembers_the_device_and_upgrades_nobody(self):
        challenge = self.signin().json()["challenge"]
        r, call = self.start(challenge)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(call.call_args.kwargs["json"]["metadata"]["purpose"], "login")
        session = r.json()["session"]
        r = self.status(challenge, session, self.attestation())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["access_token"])
        self.assertTrue(KnownDevice.objects.filter(user=self.user, device_id=NEW).exists())
        self.user.refresh_from_db()
        self.assertFalse(self.user.face_verified)
        self.assertEqual(self.user.tier, 1)
        # used once
        again = self.status(challenge, session, self.attestation())
        self.assertEqual(again.status_code, 401)

    def test_a_tier2_attestation_cannot_open_a_sign_in(self):
        challenge = self.signin().json()["challenge"]
        session = self.start(challenge)[0].json()["session"]
        r = self.status(challenge, session, self.attestation(purpose="tier2_liveness"))
        self.assertNotIn("access_token", r.json())

    def test_challenge_is_bound_to_the_device_that_signed_in(self):
        challenge = self.signin().json()["challenge"]
        r, call = self.start(challenge, device="someone-else-0003")
        self.assertEqual(r.status_code, 401)
        call.assert_not_called()

    def test_each_sign_in_gets_its_own_face_session(self):
        # Someone else with the password starts a sign-in first; then the owner,
        # on their new phone. One face session used to serve both, so the owner's
        # face check also opened the stranger's sign-in.
        stranger = "someone-else-0003"
        theirs = self.signin(stranger).json()["challenge"]
        their_session = self.start(theirs, stranger, "sdk_login_67890")[0].json()["session"]
        mine = self.signin().json()["challenge"]
        my_session = self.start(mine)[0].json()["session"]
        self.assertNotEqual(their_session, my_session)
        r = self.status(mine, my_session, self.attestation(state=my_session))
        self.assertTrue(r.json()["access_token"])
        # The owner's verified session opens nothing else.
        r = self.status(theirs, my_session, self.attestation(state=my_session), stranger)
        self.assertEqual(r.status_code, 409)
        self.assertNotIn("access_token", r.json())
        self.assertFalse(KnownDevice.objects.filter(user=self.user, device_id=stranger).exists())

    def test_a_face_session_linked_to_two_sign_ins_opens_neither(self):
        # Sign-ins that were linked to one session before each got its own.
        first = self.signin().json()["challenge"]
        session = self.start(first)[0].json()["session"]
        second = self.signin().json()["challenge"]
        LoginChallenge.objects.update(face_session=PremblyFaceSession.objects.get(state=session))
        r = self.status(second, session, self.attestation(state=session))
        self.assertEqual(r.status_code, 409)
        self.assertNotIn("access_token", r.json())

    def test_starting_again_resumes_the_sign_ins_own_session_without_a_second_charge(self):
        import requests

        challenge = self.signin().json()["challenge"]
        with patch("utility.liveness.requests.post", side_effect=requests.Timeout):
            self.assertEqual(self.post("/api/signin/face/start/", {"challenge": challenge}).status_code, 202)
        r, call = self.start(challenge)
        self.assertEqual(r.status_code, 202)
        call.assert_not_called()
        PremblyFaceSession.objects.update(status="pending", provider_session_id="sdk_login_12345")
        r, call = self.start(challenge)
        self.assertEqual(r.json()["session"], str(PremblyFaceSession.objects.get().state))
        call.assert_not_called()

    def test_failed_checks_use_up_the_challenge(self):
        challenge = self.signin().json()["challenge"]
        session = self.start(challenge)[0].json()["session"]
        for _ in range(LoginChallenge.MAX_FAILED_CHECKS):
            PremblyFaceSession.objects.filter(state=session).update(status="pending")
            self.status(challenge, session, self.attestation(passed=False))
        self.assertEqual(self.start(challenge)[0].status_code, 401)

    def test_expired_challenge_is_refused(self):
        challenge = self.signin().json()["challenge"]
        LoginChallenge.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.start(challenge)[0].status_code, 401)

    def test_accounts_that_cannot_be_face_matched_sign_in_as_before(self):
        IdentityProof.objects.filter(user=self.user).delete()
        self.assertTrue(self.signin().json()["access_token"])

    def test_first_device_on_an_account_is_not_challenged(self):
        KnownDevice.objects.filter(user=self.user).delete()
        self.assertTrue(self.signin().json()["access_token"])

    @override_settings(PREMBLY={**CONFIG, "FACE_SDK_ENABLED": False})
    def test_face_provider_off_signs_in_as_before(self):
        self.assertTrue(self.signin().json()["access_token"])

    @override_settings(NEW_DEVICE_SIGNIN_FACE_CHECK=False)
    def test_suspended_check_signs_in_on_a_new_device_and_remembers_it(self):
        with self.assertLogs("zitch.security", level="WARNING") as logs:
            self.assertTrue(self.signin().json()["access_token"])
        self.assertIn("reason=check_suspended", "\n".join(logs.output))
        self.assertFalse(LoginChallenge.objects.exists())
        self.assertTrue(KnownDevice.objects.filter(user=self.user, device_id=NEW).exists())

    @override_settings(NEW_DEVICE_SIGNIN_FACE_CHECK=False)
    def test_suspended_check_lets_a_password_reset_sign_in_on_a_new_device(self):
        body = self.reset().json()
        self.assertNotEqual(body.get("code"), "new_device_face_required")
        self.assertFalse(LoginChallenge.objects.exists())

    def reset(self, device=NEW):
        from accounts.models import OTP

        OTP.issue(phone=self.user.phone, code="246810", email=self.user.email, purpose=OTP.RESET)
        return self.post("/api/password/reset/", {"email_or_phone": self.user.phone, "otp": "246810",
                                                   "password": "Another-test-pass2!"}, device)

    def test_a_password_reset_on_a_new_device_also_waits_for_the_face_check(self):
        body = self.reset().json()
        self.assertEqual(body["code"], "new_device_face_required")
        self.assertNotIn("access_token", body)
        self.assertNotIn("refresh_token", body)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Another-test-pass2!"))
        # and that challenge opens the session once the face check passes
        session = self.start(body["challenge"])[0].json()["session"]
        r = self.status(body["challenge"], session, self.attestation())
        self.assertTrue(r.json()["access_token"])

    def test_a_password_reset_on_a_known_device_signs_in_as_before(self):
        self.assertTrue(self.reset(OLD).json()["access_token"])

    def test_a_device_let_in_while_the_check_was_suspended_is_new_once_it_is_back(self):
        with override_settings(NEW_DEVICE_SIGNIN_FACE_CHECK=False):
            self.assertTrue(self.signin().json()["access_token"])
            self.assertTrue(self.signin().json()["access_token"])   # again: still let in
        self.assertEqual(KnownDevice.objects.get(user=self.user, device_id=NEW).enrolment,
                         KnownDevice.CHECK_SUSPENDED)
        body = self.signin().json()
        self.assertEqual(body["code"], "new_device_face_required")
        self.assertNotIn("access_token", body)
        # A device remembered before enrolment was recorded keeps working as it did.
        self.assertTrue(self.signin(OLD).json()["access_token"])
        # Passing the face check makes it a known device from then on.
        session = self.start(body["challenge"])[0].json()["session"]
        self.assertTrue(self.status(body["challenge"], session, self.attestation()).json()["access_token"])
        self.assertEqual(KnownDevice.objects.get(user=self.user, device_id=NEW).enrolment,
                         KnownDevice.FACE_CHECK)
        self.assertTrue(self.signin().json()["access_token"])

    def test_a_first_device_let_in_while_suspended_is_checked_once_the_check_is_back(self):
        KnownDevice.objects.filter(user=self.user).delete()
        with override_settings(NEW_DEVICE_SIGNIN_FACE_CHECK=False):
            self.assertTrue(self.signin().json()["access_token"])
        self.assertEqual(self.signin().json()["code"], "new_device_face_required")
        # Nor does it leave the account looking device-less to the next phone.
        self.assertEqual(self.signin("someone-else-0003").json()["code"], "new_device_face_required")

    def test_a_reset_while_suspended_does_not_make_the_device_known(self):
        with override_settings(NEW_DEVICE_SIGNIN_FACE_CHECK=False):
            self.assertTrue(self.reset().json()["access_token"])
        r = self.post("/api/sigin/", {"email_or_phone": "08011112222", "password": "Another-test-pass2!"})
        self.assertEqual(r.json()["code"], "new_device_face_required")

    @override_settings(PREMBLY={**CONFIG, "FACE_SDK_ENABLED": False})
    def test_a_suspended_device_is_let_in_when_no_face_check_can_run(self):
        with override_settings(NEW_DEVICE_SIGNIN_FACE_CHECK=False):
            self.signin()
        self.assertTrue(self.signin().json()["access_token"])

    def test_a_reset_that_signs_in_remembers_the_device(self):
        # An account with no device yet: the reset's phone becomes its first, so
        # the next sign-in from anywhere else is the one that is challenged.
        KnownDevice.objects.filter(user=self.user).delete()
        self.assertTrue(self.reset(NEW).json()["access_token"])
        self.assertTrue(KnownDevice.objects.filter(user=self.user, device_id=NEW).exists())
        r = self.post("/api/sigin/", {"email_or_phone": "08011112222", "password": "Another-test-pass2!"},
                      "someone-else-0003")
        self.assertEqual(r.json()["code"], "new_device_face_required")


@override_settings(PREMBLY=CONFIG, RATELIMIT_ENABLE=False, NEW_DEVICE_SIGNIN_FACE_CHECK=True,
                   TEST_OTP={"PHONE": "", "CODE": ""})
class SignupDeviceTests(TestCase):
    """The phone that creates the account is its first known device. Before, sign-up
    remembered nothing, so whoever signed in first afterwards (with a stolen
    password, say) became "the" known device and the owner was the one challenged."""

    PHONE = "08041112222"

    def setUp(self):
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network")))

    def post(self, path, body, device):
        return self.client.post(path, body, content_type="application/json", HTTP_X_ZITCH_DEVICE=device)

    def signin(self, device):
        return self.post("/api/sigin/", {"email_or_phone": self.PHONE, "password": PASSWORD}, device)

    def sign_up(self, device):
        from accounts.models import OTP

        OTP.issue(phone=self.PHONE, code="135790", email="owner@example.test")
        r = self.post("/api/verify_otp/", {"phone": self.PHONE, "otp": "135790", "first_name": "Ada",
                                           "last_name": "Eze", "password": PASSWORD}, device)
        self.assertTrue(r.json()["access_token"])
        user = User.objects.get(phone=self.PHONE)
        user.bvn_verified = True
        user.set_bvn("12345678901")
        user.save()
        record_identity_proof(user, "bvn", "12345678901", source=IdentityProof.WEMA_FACE)
        return user

    def test_sign_up_remembers_the_phone_that_created_the_account(self):
        user = self.sign_up(OLD)
        self.assertEqual(KnownDevice.objects.get(user=user, device_id=OLD).enrolment, KnownDevice.SIGNUP)
        # Someone else with the password, on their own phone, is challenged...
        self.assertEqual(self.signin(NEW).json()["code"], "new_device_face_required")
        # ...and the owner's own phone signs in as before.
        self.assertTrue(self.signin(OLD).json()["access_token"])

    def test_the_sign_up_phone_stays_known_when_it_signed_up_during_the_suspension(self):
        # The number was proven by its SMS code: that is not a sign-in the check let through.
        with override_settings(NEW_DEVICE_SIGNIN_FACE_CHECK=False):
            self.sign_up(OLD)
        self.assertTrue(self.signin(OLD).json()["access_token"])

    def test_a_code_check_alone_remembers_nothing(self):
        from accounts.models import OTP

        OTP.issue(phone=self.PHONE, code="135790", email="owner@example.test")
        r = self.post("/api/verify_otp/", {"phone": self.PHONE, "otp": "135790", "check_only": True}, OLD)
        self.assertTrue(r.json()["verified"])
        self.assertFalse(KnownDevice.objects.exists())


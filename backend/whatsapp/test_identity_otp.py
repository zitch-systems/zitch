"""BVN/NIN verify LIVE: lookup, then a code to the line the identity is
registered to, entered in the Flow. A name match proves someone knows a name;
a code delivered to the registered line proves they control it."""
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import IdentityProof, hash_identifier
from whatsapp.flows import (FLOW_ID_STATE, IDENTITY_CHAIN, IDENTITY_RETRY, IDENTITY_SCREEN,
                            RESULT_SCREEN, SUCCESS_SCREEN, handle_flow_request, sign_identity_token)
from whatsapp.models import PendingAction, SystemSetting
from whatsapp.test_flows import MSISDN, _make_user

LOOKUP = "whatsapp.router.verify_bvn"


@override_settings(TESTING=False, DEBUG=False, PAYMENT_PROVIDER="kora", WEMA={})
class IdentityOtpTests(TestCase):

    def setUp(self):
        self._wema_disabled = patch("wallet.views._wema_funding_enabled", return_value=False)
        self._wema_disabled.start()
        self.addCleanup(self._wema_disabled.stop)
        self.user = _make_user()
        self.user.bvn_verified = False
        self.user.nin_verified = False
        self.user.save(update_fields=["bvn_verified", "nin_verified"])

    def _pa(self):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc", state=FLOW_ID_STATE,
            payload={"id_kind": "bvn"}, expires_at=timezone.now() + timedelta(minutes=10))

    def _submit(self, pa, value):
        return handle_flow_request({"action": "data_exchange",
                                    "flow_token": sign_identity_token(pa),
                                    "data": {"number": value}})

    def _pass_lookup(self, phone="08031234567"):
        return patch(LOOKUP, return_value={"success": True, "first_name": "Ada",
                                           "last_name": "Eze", "phone": f"234{phone[1:]}"})

    def test_a_good_bvn_after_a_typo_still_reaches_the_code_screen(self):
        """The retry screen must route onward too, or a corrected number would
        dead-end on the attempt that finally succeeds."""
        pa = self._pa()
        with patch(LOOKUP, return_value={"success": False, "invalid": True, "message": "no"}):
            self.assertEqual(self._submit(pa, "11111111111")["screen"], IDENTITY_RETRY)
        with self._pass_lookup(), patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}):
            resp = self._submit(pa, "22222222222")
        self.assertEqual(resp["screen"], IDENTITY_CHAIN)

    def test_a_good_bvn_challenges_the_registered_line_instead_of_verifying(self):
        pa = self._pa()
        with self._pass_lookup(), patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}) as sms:
            resp = self._submit(pa, "22222222222")
        self.assertEqual(resp["screen"], IDENTITY_CHAIN)          # the code screen, chained
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)                  # NOT yet — the code decides
        self.assertEqual(sms.call_args[0][0], "2348031234567")    # the identity's line

    def test_the_code_verifies_and_the_number_never_reaches_the_chat(self):
        pa = self._pa()
        with self._pass_lookup(), patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}) as sms:
            self._submit(pa, "22222222222")
            code = sms.call_args[0][1].split("Zitch: ")[1][:6]
        pa.refresh_from_db()
        self.assertNotIn("2348031234567", pa.payload["id_otp_to"])   # masked
        with patch("whatsapp.router.reply"):
            done = self._submit(pa, code)
        self.assertEqual(done["screen"], RESULT_SCREEN)
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)

    def test_a_wrong_code_retries_then_queues_for_review(self):
        pa = self._pa()
        with self._pass_lookup(), patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}):
            self._submit(pa, "22222222222")
        from whatsapp.flows import CODE_RETRY

        for _ in range(2):
            self.assertEqual(self._submit(pa, "000000")["screen"], CODE_RETRY)
        third = self._submit(pa, "000000")
        self.assertEqual(third["screen"], RESULT_SCREEN)
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertIn("wrong verification codes",
                      SystemSetting.get("wa_last_identity_review", ""))

    def test_a_record_with_no_phone_is_not_queued_as_a_hash_only_review(self):
        """Never auto-verify because the challenge could not be run — the whole
        point is that the lookup alone is not proof of ownership."""
        pa = self._pa()
        with patch(LOOKUP, return_value={"success": True, "first_name": "Ada",
                                         "last_name": "Eze", "phone": ""}), \
             patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.reply") as reply:
            resp = self._submit(pa, "22222222222")
        self.assertEqual(resp["screen"], RESULT_SCREEN)
        self.assertIn("did not complete", resp["data"]["message"])
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertFalse(self.user.bvn_hash)
        pa.refresh_from_db()
        self.assertNotIn("pending_review", pa.payload)
        self.assertEqual(SystemSetting.get("wa_last_identity_review", ""), "")
        self.assertIn("not verified or submitted for review", reply.call_args[0][1])

    def test_an_already_verified_identity_is_never_resubmitted_or_replaced(self):
        old_hash = hash_identifier("11111111111")
        self.user.bvn_hash = old_hash
        self.user.bvn_last4 = "1111"
        self.user.bvn_verified = True
        self.user.save(update_fields=["bvn_hash", "bvn_last4", "bvn_verified"])
        pa = self._pa()
        with patch(LOOKUP) as lookup, patch("whatsapp.router.reply"):
            self._submit(pa, "22222222222")
        lookup.assert_not_called()
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual(self.user.bvn_hash, old_hash)
        self.assertEqual(self.user.bvn_last4, "1111")

    def test_otp_failure_does_not_rollback_a_concurrently_completed_proof(self):
        concurrent_hash = hash_identifier("33333333333")

        def complete_elsewhere(*_args, **_kwargs):
            type(self.user).objects.filter(pk=self.user.pk).update(
                bvn_verified=True, bvn_hash=concurrent_hash, bvn_last4="3333")
            return "the verification code could not be delivered"

        pa = self._pa()
        with self._pass_lookup(), \
             patch("whatsapp.router._kyc_send_identity_otp", side_effect=complete_elsewhere), \
             patch("whatsapp.router.reply"):
            self._submit(pa, "22222222222")
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual(self.user.bvn_hash, concurrent_hash)
        self.assertEqual(self.user.bvn_last4, "3333")

    def test_identity_changed_during_sms_delivery_does_not_arm_the_old_code(self):
        concurrent_hash = hash_identifier("33333333333")

        def change_identity(*_args, **_kwargs):
            type(self.user).objects.filter(pk=self.user.pk).update(
                bvn_hash=concurrent_hash, bvn_last4="3333")
            return {"success": True}

        pa = self._pa()
        with self._pass_lookup(), patch("whatsapp.router.flows_live", return_value=True), \
                patch("whatsapp.router.sms_live", return_value=True), \
                patch("whatsapp.router.send_sms", side_effect=change_identity), \
                patch("whatsapp.router.reply"):
            response = self._submit(pa, "22222222222")
        self.assertEqual(response["screen"], RESULT_SCREEN)
        self.user.refresh_from_db()
        pa.refresh_from_db()
        self.assertEqual(self.user.bvn_hash, concurrent_hash)
        self.assertFalse(self.user.bvn_verified)
        self.assertNotIn("id_otp_hash", pa.payload)
        self.assertFalse(IdentityProof.objects.filter(user=self.user).exists())

    def test_bvn_typed_with_secure_form_open_still_arms_its_bound_sms_challenge(self):
        from whatsapp.router import _accept_identity_in_chat

        pa = self._pa()
        with self._pass_lookup(), patch("whatsapp.router.flows_live", return_value=True), \
                patch("whatsapp.router.sms_live", return_value=True), \
                patch("whatsapp.router.send_sms", return_value={"success": True}) as sms, \
                patch("whatsapp.router.reply"):
            # The real chat handoff temporarily parks this action at 'bvn'.
            self.assertEqual(_accept_identity_in_chat(pa, self.user, MSISDN, "22222222222"), "otp")
        pa.refresh_from_db()
        self.assertEqual(pa.state, FLOW_ID_STATE)
        self.assertEqual(pa.payload["id_otp_subject"], self.user.pk)
        self.assertEqual(pa.payload["id_otp_identity_hash"], hash_identifier("22222222222"))
        code = sms.call_args[0][1].split("Zitch: ")[1][:6]
        with patch("whatsapp.router.reply"):
            done = self._submit(pa, code)
        self.assertEqual(done["screen"], RESULT_SCREEN)
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual(self.user.bvn_hash, hash_identifier("22222222222"))

    def _armed_challenge(self):
        pa = self._pa()
        with self._pass_lookup(), patch("whatsapp.router.flows_live", return_value=True), \
                patch("whatsapp.router.sms_live", return_value=True), \
                patch("whatsapp.router.send_sms", return_value={"success": True}) as sms:
            self._submit(pa, "22222222222")
        pa.refresh_from_db()
        return pa, sms.call_args[0][1].split("Zitch: ")[1][:6]

    def test_old_identity_code_cannot_verify_a_changed_or_cleared_hash(self):
        from whatsapp.router import kyc_flow_identity_otp

        for current_hash in (hash_identifier("33333333333"), ""):
            with self.subTest(current_hash=current_hash):
                pa, code = self._armed_challenge()
                type(self.user).objects.filter(pk=self.user.pk).update(bvn_hash=current_hash)
                self.assertEqual(kyc_flow_identity_otp(pa, code)[0], "stop")
                self.user.refresh_from_db()
                self.assertFalse(self.user.bvn_verified)
                self.assertEqual(self.user.bvn_hash, current_hash)
                self.assertFalse(IdentityProof.objects.filter(user=self.user).exists())
                pa.delete()

    def test_stale_duplicate_confirmation_cannot_consume_an_identity_twice(self):
        from whatsapp.router import kyc_flow_identity_otp

        pa, code = self._armed_challenge()
        stale = PendingAction.objects.get(pk=pa.pk)
        self.assertEqual(kyc_flow_identity_otp(pa, code)[0], "ok")
        self.assertEqual(kyc_flow_identity_otp(stale, code)[0], "stop")
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual(self.user.bvn_hash, hash_identifier("22222222222"))
        self.assertEqual(IdentityProof.objects.filter(user=self.user).count(), 1)

    def test_stale_wrong_guesses_share_budget_and_expired_challenges_never_grant_proof(self):
        from whatsapp.router import kyc_flow_identity_otp

        pa, code = self._armed_challenge()
        stale = PendingAction.objects.get(pk=pa.pk)
        wrong = "999999" if code != "999999" else "888888"
        self.assertEqual(kyc_flow_identity_otp(pa, wrong)[0], "retry")
        self.assertEqual(kyc_flow_identity_otp(stale, wrong)[0], "retry")
        self.assertEqual(kyc_flow_identity_otp(pa, wrong)[0], "stop")
        self.assertEqual(kyc_flow_identity_otp(stale, code)[0], "stop")
        pa.delete()
        pa, code = self._armed_challenge()
        pa.payload["id_otp_exp"] = (timezone.now() - timedelta(seconds=1)).isoformat()
        pa.save(update_fields=["payload"])
        self.assertEqual(kyc_flow_identity_otp(pa, code)[0], "stop")
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertFalse(IdentityProof.objects.filter(user=self.user).exists())

    def test_a_failed_lookup_stays_retryable_without_creating_a_review(self):
        pa = self._pa()
        with patch(LOOKUP, return_value={"success": False,
                                         "message": "That BVN does not match the name on this account."}), \
             patch("whatsapp.router.reply"):
            resp = self._submit(pa, "22222222222")
        self.assertIn("did not complete", resp["data"]["message"])
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_hash)
        self.assertFalse(self.user.bvn_verified)
        pa.refresh_from_db()
        self.assertEqual(pa.state, FLOW_ID_STATE)
        self.assertNotIn("pending_review", pa.payload)
        self.assertEqual(SystemSetting.get("wa_last_identity_review", ""), "")

    def test_reopening_the_flow_shows_the_code_screen_not_the_number(self):
        pa = self._pa()
        with self._pass_lookup(), patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}):
            self._submit(pa, "22222222222")
        resp = handle_flow_request({"action": "INIT", "flow_token": sign_identity_token(pa)})
        self.assertEqual(resp["screen"], IDENTITY_CHAIN)
        self.assertNotEqual(resp["screen"], IDENTITY_SCREEN)


@override_settings(
    TESTING=False,
    DEBUG=False,
    WEMA={"SIMULATION": True},
    ALLOW_PRODUCTION_SIMULATION=True,
    PREMBLY={"BASE_URL": "https://prembly.invalid", "API_KEY": "staged", "APP_ID": "staged"},
)
class SimulatedIdentityFlowTests(TestCase):
    """The private Flow still collects both IDs, but the values never leave Zitch
    or determine the identity markers stored for a simulation account."""

    def setUp(self):
        self.user = _make_user()
        self.user.phone_verified = True
        self.user.email_verified = True
        self.user.bvn_verified = False
        self.user.nin_verified = False
        self.user.save(update_fields=[
            "phone_verified", "email_verified", "bvn_verified", "nin_verified",
        ])
        self.pa = PendingAction.objects.create(
            user=self.user,
            msisdn=MSISDN,
            action_type="kyc",
            state=FLOW_ID_STATE,
            payload={"id_kind": "bvn"},
            expires_at=timezone.now() + timedelta(minutes=10),
        )

    def _submit(self, value):
        return handle_flow_request({
            "action": "data_exchange",
            "flow_token": sign_identity_token(self.pa),
            "data": {"number": value},
        })

    def test_bvn_and_nin_are_entered_then_verified_without_a_live_lookup(self):
        bvn, nin = "22222222222", "33333333333"
        with patch("utility.providers.requests.post") as provider_post, \
             patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.send_flow", return_value={"success": True}), \
             patch("whatsapp.router.send_sms") as identity_sms, \
             patch("whatsapp.router.reply"):
            first = self._submit(bvn)
            # Tier 1 completes with BVN. NIN starts a separate Tier 2 action;
            # customers must not be trapped in a mandatory second-ID loop.
            self.assertFalse(PendingAction.objects.filter(pk=self.pa.pk).exists())
            self.pa = PendingAction.objects.create(
                user=self.user, msisdn=MSISDN, action_type="kyc",
                state=FLOW_ID_STATE, payload={"id_kind": "nin", "target_tier": 2},
                expires_at=timezone.now() + timedelta(minutes=10),
            )
            second = self._submit(nin)

        self.assertEqual(first["screen"], RESULT_SCREEN)
        self.assertEqual(second["screen"], RESULT_SCREEN)
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)
        self.assertTrue(self.user.nin_verified)
        self.assertEqual(self.user.tier, 1)
        self.assertEqual(
            self.user.bvn_hash,
            hash_identifier(f"simulation:bvn:{self.user.pk}"),
        )
        self.assertEqual(
            self.user.nin_hash,
            hash_identifier(f"simulation:nin:{self.user.pk}"),
        )
        self.assertNotEqual(self.user.bvn_hash, hash_identifier(bvn))
        self.assertNotEqual(self.user.nin_hash, hash_identifier(nin))
        provider_post.assert_not_called()
        identity_sms.assert_not_called()


@override_settings(TESTING=False, DEBUG=False, PAYMENT_PROVIDER="kora", WEMA={})
class InvalidIdentityIsRejectedNotQueuedTests(TestCase):
    """A wrong BVN is the customer's to correct, not an operator's to approve.

    Queueing a name mismatch was the worse half: "this number belongs to someone
    else" is exactly the request a reviewer must never wave through.
    """

    def setUp(self):
        self._wema_disabled = patch("wallet.views._wema_funding_enabled", return_value=False)
        self._wema_disabled.start()
        self.addCleanup(self._wema_disabled.stop)
        self.user = _make_user()
        self.user.bvn_verified = False
        self.user.nin_verified = False
        self.user.save(update_fields=["bvn_verified", "nin_verified"])

    def _pa(self):
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc", state=FLOW_ID_STATE,
            payload={"id_kind": "bvn"}, expires_at=timezone.now() + timedelta(minutes=10))

    def _submit(self, pa, value="22222222222"):
        return handle_flow_request({"action": "data_exchange",
                                    "flow_token": sign_identity_token(pa),
                                    "data": {"number": value}})

    def _reject(self, message="That BVN does not match the name on this account."):
        return patch(LOOKUP, return_value={"success": False, "invalid": True, "message": message})

    def test_a_wrong_bvn_asks_again_on_a_screen_that_starts_empty(self):
        """A DIFFERENT screen id, and that is the fix: WhatsApp keeps form state
        across a same-screen re-render, so re-rendering IDENTITY_SCREEN left the
        rejected digits in the box and one tap resubmitted them."""
        pa = self._pa()
        with self._reject():
            resp = self._submit(pa)
        self.assertEqual(resp["screen"], IDENTITY_RETRY)
        self.assertNotEqual(resp["screen"], IDENTITY_SCREEN)
        self.assertIn("isn't valid", resp["data"]["error"])
        self.assertIn("1 attempt(s) left", resp["data"]["error"])

    def test_a_wrong_bvn_is_never_queued_for_review(self):
        pa = self._pa()
        with self._reject():
            self._submit(pa)
        pa.refresh_from_db()
        self.assertNotIn("pending_review", pa.payload)
        self.assertEqual(SystemSetting.get("wa_last_identity_review", ""), "")

    def test_a_rejected_number_is_not_stored_on_the_account(self):
        """An identity that is not the customer's has no business being hashed
        onto their record — a reviewer might later approve what is already there."""
        pa = self._pa()
        with self._reject():
            self._submit(pa)
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_hash)
        self.assertFalse(self.user.bvn_verified)

    def test_the_retry_screen_is_bounded_so_it_cannot_be_used_to_probe(self):
        pa = self._pa()
        with self._reject(), patch("whatsapp.router.reply"):
            self.assertEqual(self._submit(pa)["screen"], IDENTITY_RETRY)
            second = self._submit(pa)
        self.assertEqual(second["screen"], RESULT_SCREEN)     # terminal, not another guess
        self.assertIn("Too many", second["data"]["message"])

    def test_an_unreachable_provider_does_not_create_an_approvable_review(self):
        """An outage is ours, but it produces no evidence for manual approval."""
        pa = self._pa()
        with patch(LOOKUP, return_value={"success": False,
                                         "message": "Identity provider unreachable: boom"}), \
             patch("whatsapp.router.reply"):
            resp = self._submit(pa)
        self.assertEqual(resp["screen"], RESULT_SCREEN)
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertFalse(self.user.nin_verified)
        self.assertFalse(self.user.bvn_hash)
        pa.refresh_from_db()
        self.assertEqual(pa.state, FLOW_ID_STATE)
        self.assertNotIn("pending_review", pa.payload)
        self.assertEqual(SystemSetting.get("wa_last_identity_review", ""), "")


class WrongPinRetriesOnAnEmptyScreenTests(TestCase):
    """A wrong PIN must not come back with the wrong PIN still in the box.

    WhatsApp keeps form state across a same-screen re-render (the reason
    PIN_CONFIRM exists), so the retry arrived pre-filled with digits already
    known to be wrong — and one tap spent another of the five attempts on them.
    """

    def setUp(self):
        from whatsapp.test_flows import _transfer_action

        self.user = _make_user()
        self.pa = _transfer_action(self.user)

    def test_a_wrong_pin_returns_a_screen_that_starts_empty(self):
        from whatsapp.flows import PIN_RETRY, PIN_SCREEN, sign_flow_token

        resp = handle_flow_request({"action": "data_exchange",
                                    "flow_token": sign_flow_token(self.pa),
                                    "data": {"pin": "999999"}})
        self.assertEqual(resp["screen"], PIN_RETRY)
        self.assertNotEqual(resp["screen"], PIN_SCREEN)
        self.assertTrue(resp["data"]["error"])
        self.assertIn("5,000", resp["data"]["amount"])       # still says what is being paid

    def test_the_correct_pin_still_executes_from_the_retry_screen(self):
        from whatsapp.flows import RESULT_SCREEN, sign_flow_token

        handle_flow_request({"action": "data_exchange",
                             "flow_token": sign_flow_token(self.pa),
                             "data": {"pin": "999999"}})
        done = handle_flow_request({"action": "data_exchange",
                                    "flow_token": sign_flow_token(self.pa),
                                    "data": {"pin": "1234"}})
        # The point of this test is that the retry screen still EXECUTES; the
        # ending is whatever the executor reported, which here is not a settled
        # success, so it lands on the outcome panel rather than closing.
        self.assertEqual(done["screen"], RESULT_SCREEN)


@override_settings(TESTING=False, DEBUG=False)
class PinResetOtpTests(TestCase):
    """A PIN reset must prove CURRENT possession of the phone, not historical
    flags: the reset opens on a live SMS code, and only the code advances — on
    the same session's next page — to the create/confirm pair."""

    def setUp(self):
        self.user = _make_user()

    def _reset(self):
        from whatsapp.router import _start_pin_reset

        sent = {}

        def capture(msisdn, token, **kw):
            sent.update(kw, token=token)
            return {"success": True}

        with patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.send_flow", side_effect=capture), \
             patch("whatsapp.router.reply"), \
             patch("whatsapp.router.sms_live", return_value=True), \
             patch("whatsapp.router.send_sms", return_value={"success": True}) as sms:
            _start_pin_reset(self.user, MSISDN)
        code = sms.call_args[0][1].split("Zitch: ")[1][:6]
        pa = PendingAction.objects.get(msisdn=MSISDN, action_type="setpin")
        return pa, code, sent

    def _submit(self, pa, **data):
        from whatsapp.flows import handle_flow_request, sign_flow_token

        with patch("whatsapp.router.reply"):
            return handle_flow_request({"action": "data_exchange",
                                        "flow_token": sign_flow_token(pa), "data": data})

    def test_the_reset_opens_on_the_code_page_not_the_pin_pad(self):
        from whatsapp.flows import CODE_SCREEN

        pa, code, sent = self._reset()
        self.assertEqual(sent["screen"], CODE_SCREEN)
        self.assertIn("PIN reset code", sent["screen_data"]["label"])
        self.assertNotIn(code, str(sent))                    # code never in the flow send

    def test_wrong_codes_sent_together_each_cost_an_attempt(self):
        # Each request reads the action, spends a third of a second checking the code,
        # then wrote back the count it had read: a burst of guesses cost one attempt.
        from whatsapp.flows import _submit_pin_reset_code

        pa, code, _ = self._reset()
        wrong = "000000" if code != "000000" else "111111"
        together = [PendingAction.objects.get(pk=pa.pk) for _ in range(2)]
        for request in together:
            _submit_pin_reset_code(request, self.user, wrong)
        pa.refresh_from_db()
        self.assertEqual(pa.payload["pin_reset_otp_attempts"], 2)

    def test_only_the_code_reaches_the_pin_pair_and_the_reset_completes(self):
        from whatsapp.flows import CODE_RETRY, PIN_CHAIN, PIN_CONFIRM, SUCCESS_SCREEN

        pa, code, _ = self._reset()
        wrong = self._submit(pa, number="000000")
        self.assertEqual(wrong["screen"], CODE_RETRY)         # empty box, reason stated
        pa.refresh_from_db()
        ok = self._submit(pa, number=code)
        self.assertEqual(ok["screen"], PIN_CHAIN)             # same session, next page
        pa.refresh_from_db()
        self.assertNotIn("pin_reset_otp_hash", pa.payload)    # single-use
        first = self._submit(pa, pin="246810")
        self.assertEqual(first["screen"], PIN_CONFIRM)
        done = self._submit(pa, pin="246810")
        self.assertEqual(done["screen"], RESULT_SCREEN)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_transaction_pin("246810"))

    def _complete_reset(self):
        pa, code, _ = self._reset()
        self._submit(pa, number=code)
        pa.refresh_from_db()
        self._submit(pa, pin="246810")
        pa.refresh_from_db()
        with patch("utility.providers.send_email",
                   return_value={"success": True}) as mail:
            self._submit(pa, pin="246810")
        return mail

    def test_a_completed_reset_emails_the_owner_a_security_notice(self):
        # The chat reset proves only possession of the phone number, so a SIM
        # swap is enough. The verified email is the channel that does not move
        # with the SIM, so the owner hears about it at once.
        mail = self._complete_reset()
        mail.assert_called_once()
        to, subject, text = mail.call_args[0][:3]
        self.assertEqual(to, "ada@zitch.test")
        self.assertEqual(subject, "Your Zitch PIN was changed")
        self.assertIn("changed on WhatsApp", text)
        self.assertIn("If this wasn't you", text)
        self.assertNotIn("246810", text + str(mail.call_args))   # never the PIN

    def test_an_unverified_email_gets_no_notice(self):
        # The chat reset itself requires a verified email; the helper still
        # refuses to write to an address nobody proved.
        from whatsapp.flows import _email_pin_changed_notice

        self.user.email_verified = False
        with patch("utility.providers.send_email") as mail:
            _email_pin_changed_notice(self.user)
        mail.assert_not_called()

    def test_a_failed_notice_does_not_undo_the_reset(self):
        pa, code, _ = self._reset()
        self._submit(pa, number=code)
        pa.refresh_from_db()
        self._submit(pa, pin="246810")
        pa.refresh_from_db()
        with patch("utility.providers.send_email", side_effect=RuntimeError("down")):
            done = self._submit(pa, pin="246810")
        self.assertEqual(done["screen"], RESULT_SCREEN)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_transaction_pin("246810"))

    def test_three_wrong_codes_cancel_the_reset(self):
        from whatsapp.flows import CODE_RETRY, SUCCESS_SCREEN

        pa, code, _ = self._reset()
        for _ in range(2):
            self.assertEqual(self._submit(pa, number="000000")["screen"], CODE_RETRY)
            pa.refresh_from_db()
        third = self._submit(pa, number="000000")
        self.assertEqual(third["screen"], RESULT_SCREEN)
        self.assertIn("cancelled", third["data"]["message"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_transaction_pin("1234"))   # unchanged

    def test_no_sms_channel_refuses_the_chat_reset_outright(self):
        from whatsapp.router import _start_pin_reset

        replies = []
        with patch("whatsapp.router.flows_live", return_value=True), \
             patch("whatsapp.router.send_flow") as flow, \
             patch("whatsapp.router.reply", side_effect=lambda m, t, **k: replies.append(t)), \
             patch("whatsapp.router.sms_live", return_value=False):
            _start_pin_reset(self.user, MSISDN)
        flow.assert_not_called()                              # no pad without the code
        self.assertIn("can't be reset yet", "\n".join(replies))
        self.assertIn("Reply *reset pin*", "\n".join(replies))
        self.assertNotIn("Zitch app", "\n".join(replies))
        self.assertFalse(PendingAction.objects.filter(msisdn=MSISDN,
                                                      action_type="setpin").exists())


class CodeChallengeDeadlineTests(TestCase):
    """A flow waiting on a 10-minute SMS code must not expire in two minutes.

    The PIN reset inherited PIN_TTL from the armed-payment path, so the SMS said
    "expires in 10 minutes" while the action it unlocked died after 2 — making the
    only chat route out of a 24h PIN lockout unusable on a slow network, and then
    reporting it as an expired *payment*.
    """

    def setUp(self):
        pass

    def test_a_pin_reset_outlives_its_own_sms_code(self):
        from django.utils import timezone

        from whatsapp.router import PIN_TTL, _flow_deadline

        code_exp = timezone.now() + timedelta(minutes=10)
        deadline = _flow_deadline("flow_pin", {"pin_reset_otp_exp": code_exp.isoformat()})
        self.assertGreater(deadline, code_exp,
                           "the action must still exist when the code is entered")
        self.assertGreater(deadline, timezone.now() + PIN_TTL)

    def test_once_the_code_is_consumed_the_short_clock_resumes(self):
        from django.utils import timezone

        from whatsapp.router import PIN_TTL, _flow_deadline

        # No code in the payload -> the ordinary armed-PIN window applies again.
        deadline = _flow_deadline("flow_pin", {})
        self.assertLessEqual(deadline, timezone.now() + PIN_TTL + timedelta(seconds=5))


@override_settings(TESTING=False, DEBUG=False)
class AccountOtpScreenNamesTheIdentityRecordTests(TestCase):
    """The bank's code goes to the phone on the BVN/NIN record, not the Zitch line.

    This screen used to mask and display the customer's OWN number, on the belief
    that ALAT texts the phoneNumber supplied at creation. It does not — it validates
    the identity against its register and sends the consent code to the line held
    there. Showing the Zitch number sent people to a silent handset and made the NIN
    step read as though it wanted a BVN code, which is exactly how it was reported.
    """

    def setUp(self):
        self.user = _make_user()

    def _pa(self, payload):
        from whatsapp.router import _flow_deadline
        return PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="add_account",
            state=FLOW_ID_STATE, payload=payload,
            expires_at=_flow_deadline("otp"))

    def _screen(self, payload):
        from whatsapp.flows import _account_otp_screen
        return _account_otp_screen(self._pa(payload))["data"]

    def test_it_names_the_record_and_never_the_customers_own_number(self):
        digits = "".join(ch for ch in str(self.user.phone or "") if ch.isdigit())
        for payload, kind in (({"using_bvn": False}, "NIN"), ({"using_bvn": True}, "BVN")):
            with self.subTest(kind=kind):
                data = self._screen(payload)
                self.assertIn(f"registered on your {kind}", data["summary"])
                # Not even the masked head/tail the old screen showed: any slice of
                # the account's own number is a pointer to the wrong handset.
                self.assertNotIn(digits[-4:], data["summary"])
                self.assertNotIn(digits[:4], data["summary"])

    def test_tracking_record_overrides_a_stale_bvn_label_for_nin(self):
        from wallet.models import WemaProvisioningAttempt
        from whatsapp.flows import _account_otp_screen

        attempt = WemaProvisioningAttempt.objects.create(
            user=self.user,
            tracking_id="nin-track-1",
            identity_type=WemaProvisioningAttempt.NIN,
            identity_hash=hash_identifier("33333333333"),
            identity_last4="3333",
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        pa = self._pa({
            "tracking_id": attempt.tracking_id,
            "using_bvn": True,
            "id_type": "bvn",
        })
        data = _account_otp_screen(pa)["data"]
        self.assertIn("registered on your NIN", data["summary"])
        self.assertNotIn("registered on your BVN", data["summary"])

    def test_a_blank_tracking_id_does_not_borrow_another_attempts_identity(self):
        """Wema does not always return a tracking id, and `filter(tracking_id="")`
        then matches whatever other row for this user carries an empty one. For a
        customer with a verified BVN that is very likely the BVN row - which is
        how a NIN challenge came to be labelled BVN on a live account."""
        from wallet.models import WemaProvisioningAttempt
        from whatsapp.flows import _account_otp_screen

        WemaProvisioningAttempt.objects.create(
            user=self.user,
            tracking_id="",                       # the row a blank key would match
            identity_type=WemaProvisioningAttempt.BVN,
            identity_hash=hash_identifier("22222222222"),
            identity_last4="2222",
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        data = _account_otp_screen(self._pa({"tracking_id": "", "using_bvn": False}))["data"]
        self.assertIn("registered on your NIN", data["summary"])
        self.assertNotIn("registered on your BVN", data["summary"])

    def test_the_hint_sends_an_unreachable_customer_to_face_not_resend(self):
        """A resend goes back to the same registered line, so offering it as the
        remedy is a loop. The face route is the one that can actually finish."""
        data = self._screen({"using_bvn": False})
        self.assertIn("face", data["error"].lower())
        self.assertNotIn("RESEND", data["error"])

    def test_it_falls_back_to_the_menu_choice_when_the_rail_is_not_recorded_yet(self):
        self.assertIn("BVN", self._screen({"id_type": "bvn"})["summary"])
        self.assertIn("NIN", self._screen({"id_type": "nin"})["summary"])


@override_settings(TESTING=False, DEBUG=False)
class IdentityOtpScreenNeverGuessesBvnTests(TestCase):
    """The KYC identity challenge must not label itself BVN by default.

    `_identity_otp_screen` derived its label from
    `(payload.get("id_otp_kind") or "bvn").upper()`, so any session reaching this
    screen without that key rendered "BVN code" and told the customer a BVN code
    had been sent. On a NIN verification that names the wrong document and points
    at the wrong phone. It is the same defect that was fixed on the account-
    creation screen, still live on this second code path.
    """

    def setUp(self):
        self.user = _make_user()

    def _screen(self, payload, error=""):
        from whatsapp.flows import _identity_otp_screen
        from whatsapp.router import _flow_deadline
        pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc",
            state=FLOW_ID_STATE, payload=payload,
            expires_at=_flow_deadline("otp"))
        return _identity_otp_screen(pa, error=error)["data"]

    def test_a_nin_challenge_is_labelled_nin(self):
        data = self._screen({"id_otp_kind": "nin", "id_otp_to": "•••••6789"})
        self.assertEqual(data["label"], "NIN code")
        self.assertNotIn("BVN", data["summary"])

    def test_a_bvn_challenge_is_still_labelled_bvn(self):
        data = self._screen({"id_otp_kind": "bvn", "id_otp_to": "•••••6789"})
        self.assertEqual(data["label"], "BVN code")

    def test_an_unknown_identity_is_never_called_bvn(self):
        """The whole bug in one assertion: with nothing in the payload saying
        which document this is, the old code asserted BVN."""
        data = self._screen({})
        self.assertNotIn("BVN", data["label"])
        self.assertNotIn("BVN", data["summary"])
        self.assertEqual(data["label"], "Verification code")

    def test_it_falls_back_to_the_menu_choice_before_giving_up(self):
        """id_type is written when the customer picks the rail, so it is a
        truthful answer when the challenge key is missing."""
        data = self._screen({"id_type": "nin"})
        self.assertEqual(data["label"], "NIN code")
        self.assertIn("NIN", data["summary"])

    def test_a_junk_identity_value_is_not_echoed_into_the_screen(self):
        data = self._screen({"id_otp_kind": "passport"})
        self.assertEqual(data["label"], "Verification code")
        self.assertNotIn("PASSPORT", data["summary"])

"""The bank face check, in chat.

The chat can only ever hand over a link. The outcome arrives on our own callback,
so nothing in this module may mark anybody verified — a customer who opens the
bank's page and closes it is exactly as unverified as one who never tapped.

The other property under test is that the identity number never lands in the
thread: it is collected in the encrypted Flow, and where there is no Flow the step
is skipped rather than asked for in clear.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from wallet.models import WemaFaceSession
from wallet.services import get_or_create_wallet

from . import router
from .models import PendingAction, WaMessageLog, WhatsAppLink

User = get_user_model()
MSISDN = "2348011113333"

FACE_ON = {"KEYS": {"wallet": "k"}, "CHANNEL_ID": "c", "SIMULATION": False,
           "FACE_VERIFY_URL": "https://face.example/", "CALLBACK_TOKEN": "tok",
           "CALLBACK_TOKEN_PREV": "", "CALLBACK_ENFORCE_IPS": False, "CALLBACK_IPS": []}
# The face rail needs the channel id (x_tk) and a base URL — see utility.wema._face_key.
FACE_OFF = {**FACE_ON, "CHANNEL_ID": "", "FACE_VERIFY_URL": ""}


#: The identity this test account has actually PROVEN. The face session must bind
#: to it — see accounts.views.face_identity_error.
VERIFIED_BVN = "22222222222"


def _user(**flags):
    from accounts.models import hash_identifier
    u = User.objects.create(username="f1", phone="08010000009", email="f@z.ng",
                            first_name="Ada", last_name="Eze", tier=1,
                            email_verified=True, phone_verified=True,
                            bvn_verified=True, nin_verified=True,
                            bvn_hash=hash_identifier(VERIFIED_BVN), **flags)
    u.save()
    get_or_create_wallet(u)
    WhatsAppLink.objects.create(user=u, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
    return u


@override_settings(WEMA=FACE_ON)
class FaceStepLadderTests(TestCase):
    def test_funded_account_without_identity_proof_offers_tier1_bvn_face(self):
        # An account callback may arrive before the OTP is completed. Its NUBAN
        # is a funding route, not proof of BVN ownership.
        u = _user()
        u.bvn_verified = u.nin_verified = False
        u.bvn_hash = ""
        u.tier = 0
        u.save(update_fields=["bvn_verified", "nin_verified", "bvn_hash", "tier"])
        wallet = get_or_create_wallet(u)
        wallet.account_number = "0100000456"
        wallet.save(update_fields=["account_number", "updated"])

        with patch.object(router, "_face_step_available", return_value=True), \
                patch.object(router, "reply"), \
                patch.object(router, "reply_buttons") as buttons:
            router._start_kyc(u, MSISDN)
            pa = PendingAction.objects.get(user=u, action_type="kyc")
            self.assertEqual(pa.state, router.BVN_METHOD_STATE)
            self.assertEqual(buttons.call_args.args[2],
                             [("bvn_face", "Verify BVN with face"),
                              ("use_nin", "Use NIN instead")])
            with patch.object(router, "_send_identity_flow", return_value=True) as flow:
                router._advance_kyc(pa, u, MSISDN, "bvn_face")
            flow.assert_called_once_with(pa, "bvn", fallback_state=router.FACE_ID_STATE)
        u.refresh_from_db()
        self.assertFalse(u.bvn_verified)
        self.assertEqual(u.tier, 1)

    @override_settings(WEMA=FACE_OFF)
    def test_funded_account_without_face_rail_does_not_offer_tier2(self):
        u = _user()
        u.bvn_verified = u.nin_verified = False
        u.bvn_hash = ""
        u.tier = 0
        u.save(update_fields=["bvn_verified", "nin_verified", "bvn_hash", "tier"])
        wallet = get_or_create_wallet(u)
        wallet.account_number = "0100000456"
        wallet.save(update_fields=["account_number", "updated"])
        with patch.object(router, "reply") as reply:
            router._start_kyc(u, MSISDN)
        self.assertIn("contact Zitch support", reply.call_args.args[1])
        self.assertNotIn("Tier 2", reply.call_args.args[1])

    def test_old_nin_face_button_routes_to_prembly_without_restarting_identity(self):
        u = _user()
        u.nin_verified = False
        u.save(update_fields=["nin_verified"])
        pa = PendingAction.objects.create(
            user=u, msisdn=MSISDN, action_type="kyc", state=router.KYC_UPGRADE_STATE,
            payload={}, expires_at=router._flow_deadline("idle"))
        with patch.object(router, "_send_web_verification") as web, \
                patch.object(router, "_send_identity_flow") as flow:
            router._advance_kyc(pa, u, MSISDN, "nin_face")
        web.assert_called_once_with(u, MSISDN, 2)
        flow.assert_not_called()
        u.refresh_from_db()
        self.assertTrue(u.bvn_verified)
        self.assertFalse(u.nin_verified)

    def test_hosted_face_is_not_a_separate_kyc_rung(self):
        u = _user()
        self.assertNotIn("face", router._kyc_outstanding(u))
        self.assertNotIn("Face check", router._kyc_status_lines(u))

    def test_tier2_face_status_does_not_change_the_identity_ladder(self):
        u = _user(face_verified=True)
        self.assertNotIn("face", router._kyc_outstanding(u))

    @override_settings(WEMA=FACE_OFF)
    def test_the_step_is_hidden_when_the_rail_is_not_configured(self):
        # A rung nobody can ever climb reads as a broken account.
        u = _user()
        self.assertNotIn("face", router._kyc_outstanding(u))
        self.assertNotIn("Face check", router._kyc_status_lines(u))

    def test_unverified_tier1_identity_rungs_are_bvn_only(self):
        u = _user()
        u.bvn_verified = u.nin_verified = False
        u.save(update_fields=["bvn_verified", "nin_verified"])
        self.assertEqual(router._kyc_outstanding(u), ["bvn"])


@override_settings(WEMA=FACE_ON)
class FaceLinkTests(TestCase):
    def setUp(self):
        self.user = _user()
        self.pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc", state="idle",
            payload={}, expires_at=router._flow_deadline("idle"))

    def test_the_link_is_sent_as_a_button_and_nothing_is_marked_verified(self):
        with patch.object(router, "send_cta_url") as cta, patch.object(router, "reply"):
            router._kyc_send_face_link(self.pa, self.user, MSISDN, "bvn", "22222222222")
        self.user.refresh_from_db()
        self.assertFalse(self.user.face_verified)
        cta.assert_called_once()
        self.assertIn("face.example", cta.call_args.args[2])

    def test_account_otp_also_offers_hosted_face_as_an_alternative(self):
        with patch.object(router, "send_cta_url", return_value={"success": True}) as cta:
            offered = router._send_identity_face_option(
                self.pa, self.user, MSISDN, "bvn", VERIFIED_BVN)
        self.assertTrue(offered)
        self.assertEqual(WemaFaceSession.objects.filter(user=self.user).count(), 1)
        body, url = str(cta.call_args.args[1]), str(cta.call_args.args[2])
        # It must read as a REPLACEMENT for the code, not a second thing to also do.
        self.assertIn("instead", body)
        self.assertIn("no SMS code at all", body)
        # And it must say WHY the SMS may never arrive: ALAT sends it to the phone on
        # the identity record, so "resend" is not the remedy this customer needs.
        self.assertIn("registered", body)
        self.assertIn("BVN", body)
        self.assertNotIn(VERIFIED_BVN, body)
        self.assertIn("face.example", url)

    def test_account_sms_otp_can_switch_to_face_without_exposing_identity(self):
        self.pa.action_type = "add_account"
        self.pa.state = "otp"
        self.pa.payload = {"tracking_id": "TRACK", "using_bvn": False}
        self.pa.save(update_fields=["action_type", "state", "payload"])

        with patch.object(router, "_send_identity_flow", return_value=True) as flow, \
             patch.object(router, "reply") as rep:
            router._advance_add_account(self.pa, self.user, MSISDN, "face")

        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, router.FACE_ID_STATE)
        self.assertEqual(self.pa.payload["id_type"], "nin")
        self.assertEqual(self.pa.payload["id_purpose"], "account_face")
        self.assertNotIn("identity", self.pa.payload)
        flow.assert_called_once_with(self.pa, "nin", fallback_state=router.FACE_ID_STATE)
        self.assertIn("secure form", str(rep.call_args.args[1]))

    def test_a_menu_number_leaves_the_upgrade_card(self):
        # 2 Dec 2026: "8" then "7" (My account details) was answered with
        # "Choose the upgrade you want" instead of the account details.
        self.pa.state = router.KYC_UPGRADE_STATE
        self.pa.save(update_fields=["state"])
        with patch.object(router, "handle_inbound") as inbound:
            router._advance_kyc(self.pa, self.user, MSISDN, "7")
        inbound.assert_called_once_with(MSISDN, "7")
        self.assertFalse(PendingAction.objects.filter(pk=self.pa.pk).exists())

    def test_tier2_does_not_present_hosted_identity_as_liveness(self):
        self.pa.state = router.KYC_UPGRADE_STATE
        self.pa.save(update_fields=["state"])

        with patch.object(router, "send_cta_url", return_value={"success": True}) as cta, \
             patch.object(router, "_send_identity_flow") as identity_flow, \
             patch.object(router, "reply") as reply:
            router._advance_kyc(self.pa, self.user, MSISDN, "tier2")

        identity_flow.assert_not_called()
        cta.assert_not_called()
        body = str(reply.call_args.args[1])
        self.assertIn("Your verified identity is saved", body)
        self.assertIn("temporarily unavailable", body)
        self.assertFalse(self.user.face_verified)

    def test_the_session_binds_the_identity_that_was_entered(self):
        from accounts.models import hash_identifier
        with patch.object(router, "send_cta_url"), patch.object(router, "reply"):
            router._kyc_send_face_link(self.pa, self.user, MSISDN, "bvn", VERIFIED_BVN)
        s = WemaFaceSession.objects.get(user=self.user)
        self.assertEqual(s.identity_type, "bvn")
        self.assertEqual(s.identity_hash, hash_identifier(VERIFIED_BVN))
        self.assertEqual(s.status, WemaFaceSession.PENDING)

    def test_the_number_never_appears_in_the_chat_body(self):
        # The URL carries the BVN to the bank, but it rides inside a CTA button where
        # only the label shows. The message BODY must not repeat it — pasted into the
        # text it would sit in the customer's history in clear, forever.
        with patch.object(router, "send_cta_url") as cta, patch.object(router, "reply"):
            router._kyc_send_face_link(self.pa, self.user, MSISDN, "bvn", "22222222222")
        body = str(cta.call_args.args[1])
        self.assertNotIn("22222222222", body)
        self.assertNotIn("http", body)

    def test_the_session_state_is_never_shown_to_the_customer(self):
        # It is the capability that completes the verification; it belongs in the
        # callback URL and nowhere a screenshot could carry it.
        with patch.object(router, "send_cta_url") as cta, patch.object(router, "reply"):
            router._kyc_send_face_link(self.pa, self.user, MSISDN, "bvn", "22222222222")
        state = WemaFaceSession.objects.get(user=self.user).state
        self.assertNotIn(state, str(cta.call_args.args[1]))

    def test_without_a_flow_the_step_is_skipped_not_asked_in_chat(self):
        # The number is only being forwarded, so a clear-text BVN in the thread
        # would buy nothing at all.
        with patch.object(router, "_send_identity_flow", return_value=False), \
             patch.object(router, "reply") as rep, \
             patch.object(router, "_kyc_next"):
            router._kyc_start_face_step(self.pa, self.user, MSISDN)
        sent = " ".join(str(c.args[1]) for c in rep.call_args_list)
        self.assertNotIn("11-digit", sent)
        self.assertNotIn("Zitch app", sent)
        self.assertIn("Reply *8*", sent)


@override_settings(WEMA=FACE_ON)
class FaceCallbackNotifiesChatTests(TestCase):
    def test_failed_creation_does_not_claim_pending_or_promise_an_sms(self):
        from wallet.wema_callbacks import _tell_whatsapp_face_passed
        user = _user()
        with patch("whatsapp.router.reply") as reply:
            _tell_whatsapp_face_passed(user, "bvn", account_failed=True)
        message = reply.call_args.args[1]
        self.assertIn("needs review", message)
        self.assertNotIn("account is being created", message)
        self.assertNotIn("SMS code already sent", message)

    def test_the_retry_message_names_the_reply_that_sends_a_new_face_link(self):
        """Menu option 6 is Add money. The word that gets a new face check is
        *verify*: it opens identity verification, which offers the face check."""
        from wallet.wema_callbacks import _tell_whatsapp_face_retry
        user = _user()
        user.bvn_verified = user.nin_verified = False
        user.bvn_hash = ""
        user.tier = 0
        user.save(update_fields=["bvn_verified", "nin_verified", "bvn_hash", "tier"])
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.IN, text="hi")
        with patch("whatsapp.router.reply") as reply, self.captureOnCommitCallbacks(execute=True):
            _tell_whatsapp_face_retry(user.id, "bvn", correlation="c-1")
        text = reply.call_args.args[1]
        self.assertIn("reply *verify* for a new one", text)
        self.assertNotIn("*6*", text)
        with patch.object(router, "_face_step_available", return_value=True), \
                patch.object(router, "reply"), \
                patch.object(router, "reply_buttons") as buttons:
            router.handle_inbound(MSISDN, "verify")
        self.assertIn("bvn_face", [choice for choice, _label in buttons.call_args.args[2]])

    def test_the_retry_message_is_sent_once_per_check_and_as_the_template_once_the_window_closed(self):
        """The bank's answer can come after the customer's 24-hour window, and a
        repeated callback must not repeat the message."""
        from wallet.wema_callbacks import _tell_whatsapp_face_retry
        user = _user()
        with patch("whatsapp.router.reply") as reply, \
                patch("whatsapp.router.reply_template",
                      return_value={"success": True, "message_id": "wamid.F"}) as template, \
                self.captureOnCommitCallbacks(execute=True):
            _tell_whatsapp_face_retry(user.id, "bvn", correlation="c-2")
            _tell_whatsapp_face_retry(user.id, "bvn", correlation="c-2")
        reply.assert_not_called()
        template.assert_called_once()
        summary, reference = template.call_args.args[2]
        self.assertIn("could not confirm your BVN face check", summary)
        self.assertIn("reply verify", summary)
        self.assertEqual(reference, "BVN face check")

    def test_verified_face_without_account_does_not_restart_identity_flow(self):
        from datetime import timedelta
        from django.utils import timezone
        user = _user()
        WemaFaceSession.objects.create(
            user=user, state="v" * 40, identity_type="bvn",
            identity_hash=user.bvn_hash, status=WemaFaceSession.VERIFIED,
            expires_at=timezone.now() + timedelta(minutes=20))
        with patch.object(router.wallet_views, "_wema_funding_enabled", return_value=True), \
                patch.object(router, "attach_existing_bank_account", return_value=(None, "not found")), \
                patch.object(router, "reply") as reply, \
                patch.object(router, "_send_identity_flow") as flow:
            router._start_add_account(user, MSISDN)
        flow.assert_not_called()
        self.assertIn("needs review", reply.call_args.args[1])
        self.assertFalse(PendingAction.objects.filter(user=user).exists())

    def test_existing_customer_is_not_sent_through_identity_and_face_again(self):
        """The bank refuses a second account for an identity it already holds an
        account for, so another BVN/face round can only be refused the same way."""
        from datetime import timedelta

        from django.core.cache import cache
        from django.utils import timezone

        user = _user()
        WemaFaceSession.objects.create(
            user=user, state="e" * 40, identity_type="bvn", identity_hash=user.bvn_hash,
            status=WemaFaceSession.FAILED, account_state="review_required",
            account_failure_category="existing_customer",
            expires_at=timezone.now() + timedelta(minutes=20))
        cache.delete(f"wema-existing-customer:{user.pk}")
        with patch.object(router.wallet_views, "_wema_funding_enabled", return_value=True), \
                patch.object(router, "attach_existing_bank_account",
                             return_value=(None, "The bank did not return the existing account.")), \
                patch.object(router, "reply") as reply, \
                patch.object(router, "_send_identity_flow") as flow, \
                patch("utility.alerts.alert") as alert:
            router._start_add_account(user, MSISDN)
        flow.assert_not_called()
        self.assertIn("already holds an account for your BVN", reply.call_args.args[1])
        self.assertFalse(PendingAction.objects.filter(user=user).exists())
        alert.assert_called_once()
        self.assertNotIn(VERIFIED_BVN, str(alert.call_args))

    def test_verified_face_without_account_pages_someone_to_review_it(self):
        """The chat promises a review; the page is what actually requests one.

        This branch returned before the paging block below it, so "account setup
        needs review ... we will confirm when your account is ready" was sent to
        a customer while no alert fired and no human was asked to look. The
        paging block's own comment names that failure: an incomplete provider
        record must not "sit silently behind a reassuring chat message".
        """
        from datetime import timedelta

        from django.core.cache import cache
        from django.utils import timezone

        user = _user()
        WemaFaceSession.objects.create(
            user=user, state="p" * 40, identity_type="bvn",
            identity_hash=user.bvn_hash, status=WemaFaceSession.VERIFIED,
            expires_at=timezone.now() + timedelta(minutes=20))
        # The page is throttled per user/hour, so a leaked key would mask it.
        cache.delete(f"wema-missing-nuban:{user.pk}")
        with patch.object(router.wallet_views, "_wema_funding_enabled", return_value=True), \
                patch.object(router, "attach_existing_bank_account",
                             return_value=(None, "not found")), \
                patch.object(router, "reply") as reply, \
                patch("utility.alerts.alert") as alert:
            router._start_add_account(user, MSISDN)

        self.assertIn("needs review", reply.call_args.args[1])
        alert.assert_called_once()
        self.assertEqual(alert.call_args.kwargs["user_id"], user.pk)
        self.assertEqual(alert.call_args.kwargs["level"], "error")
        # The page carries no identity number, only a recovery detail.
        self.assertNotIn(VERIFIED_BVN, str(alert.call_args))

    def test_the_customer_is_told_when_the_bank_confirms(self):
        from datetime import timedelta

        from django.utils import timezone

        from accounts.models import hash_identifier
        user = _user()
        session = WemaFaceSession.objects.create(
            user=user, state="q" * 40, identity_type="bvn",
            identity_hash=hash_identifier("22222222222"),
            expires_at=timezone.now() + timedelta(minutes=20))
        with patch("whatsapp.router.reply") as rep:
            res = self.client.post(f"/webhooks/wema/face/{session.state}",
                                   {"success": True, "c_id": "C1", "id": "22222222222"},
                                   content_type="application/json")
        self.assertEqual(res.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.bvn_verified)
        self.assertFalse(user.face_verified)
        rep.assert_called_once()
        self.assertIn("BVN verified by face", str(rep.call_args.args[1]))

    def test_a_messaging_failure_never_fails_the_callback(self):
        # The tier is already lifted; a 500 here would have the bank retry a
        # verification that already succeeded.
        from datetime import timedelta

        from django.utils import timezone

        from accounts.models import hash_identifier
        user = _user()
        session = WemaFaceSession.objects.create(
            user=user, state="r" * 40, identity_type="bvn",
            identity_hash=hash_identifier("22222222222"),
            expires_at=timezone.now() + timedelta(minutes=20))
        with patch("whatsapp.router.reply", side_effect=RuntimeError("wa down")):
            res = self.client.post(f"/webhooks/wema/face/{session.state}",
                                   {"success": True, "c_id": "C1", "id": "22222222222"},
                                   content_type="application/json")
        self.assertEqual(res.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.bvn_verified)
        self.assertFalse(user.face_verified)

    def test_failed_face_account_start_keeps_the_sms_otp_fallback(self):
        from wallet.wema_callbacks import _tell_whatsapp_face_passed

        user = _user()
        action = PendingAction.objects.create(
            user=user, msisdn=MSISDN, action_type="add_account", state="otp",
            payload={"tracking_id": "TRACK"}, expires_at=router._flow_deadline("otp"),
        )
        with patch("whatsapp.router.reply") as rep:
            _tell_whatsapp_face_passed(user, "bvn", account_failed=True)
        self.assertTrue(PendingAction.objects.filter(pk=action.pk).exists())
        self.assertIn("enter the SMS code", str(rep.call_args.args[1]))


@override_settings(WEMA=FACE_ON)
class TypedInChatTests(TestCase):
    """The face step asks for the identity in the Flow — but a customer can always
    type it into the thread instead, and that path had no branch at all.

    They were told "Got it", dropped at the main menu, and no face check was ever
    started — with their BVN left sitting in the chat. Refusing the number at that
    point would cost them the step and save nothing, since it is already in their
    history, so it is accepted and the deletion tip is named.
    """

    def setUp(self):
        self.user = _user()
        self.pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc",
            state=router.FACE_ID_STATE, payload={"id_kind": "bvn", "id_purpose": "face"},
            expires_at=router._flow_deadline("idle"))

    def test_a_typed_number_still_starts_the_face_check(self):
        with patch.object(router, "send_cta_url") as cta, \
             patch.object(router, "reply"), patch.object(router, "_kyc_next"):
            router._advance_kyc(self.pa, self.user, MSISDN, "22222222222")
        cta.assert_called_once()
        self.assertIn("face.example", cta.call_args.args[2])
        self.assertEqual(WemaFaceSession.objects.filter(user=self.user).count(), 1)

    def test_the_customer_is_told_how_to_remove_it_from_the_thread(self):
        with patch.object(router, "send_cta_url"), \
             patch.object(router, "reply") as rep, patch.object(router, "_kyc_next"):
            router._advance_kyc(self.pa, self.user, MSISDN, "22222222222")
        sent = " ".join(str(c.args[1]) for c in rep.call_args_list).lower()
        self.assertIn("delete", sent)

    def test_a_short_number_is_re_asked_not_dumped_to_the_menu(self):
        with patch.object(router, "send_cta_url") as cta, \
             patch.object(router, "reply") as rep, patch.object(router, "send_menu") as menu:
            router._advance_kyc(self.pa, self.user, MSISDN, "12345")
        cta.assert_not_called()
        menu.assert_not_called()
        self.assertIn("11 digits", str(rep.call_args.args[1]))

    def test_the_identity_is_not_re_verified(self):
        # It is forwarded to the bank, not checked here. Routing it through the
        # ordinary bvn/nin branch would re-run verification on an identity the
        # customer has already proven — and never send the link.
        with patch.object(router, "send_cta_url"), patch.object(router, "reply"), \
             patch.object(router, "_kyc_next"), \
             patch.object(router, "_kyc_submit_identity") as submit:
            router._advance_kyc(self.pa, self.user, MSISDN, "22222222222")
        submit.assert_not_called()


@override_settings(WEMA=FACE_ON)
class VerifiedIdentityMissingAccountRecoveryTests(TestCase):
    """A verified identity without a NUBAN must never collapse to a dead end."""

    def setUp(self):
        self.user = _user()
        self.pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="add_account", state="bvn",
            payload={"id_type": "bvn", "verification_method": "face"},
            expires_at=router._flow_deadline("bvn"))

    def test_stale_bvn_action_opens_account_recovery_instead_of_stopping(self):
        with patch.object(router, "attach_existing_bank_account",
                          return_value=(None, "not found")), \
             patch.object(router, "_send_identity_face_option",
                          return_value=True) as face, \
             patch.object(router, "reply") as send:
            outcome = router._account_submit_identity(
                self.pa, self.user, MSISDN, VERIFIED_BVN)

        self.assertEqual(outcome, "adopted")
        face.assert_called_once_with(
            self.pa, self.user, MSISDN, "bvn", VERIFIED_BVN,
            account_setup=True)
        self.assertIn("finish issuing your account number",
                      str(send.call_args.args[1]).lower())
        self.assertFalse(PendingAction.objects.filter(pk=self.pa.pk).exists())


@override_settings(WEMA=FACE_ON)
class TheKycRailAlsoOffersFaceBesideItsCodeTests(TestCase):
    """Account creation already sent the face option beside its OTP; the KYC ladder
    did not, and that is the rail where it matters most.

    Its code goes to the line registered against the IDENTITY — routinely not the
    phone the customer is holding — so resending cannot help, and the step simply
    ended for those customers.
    """

    def setUp(self):
        self.user = _user()
        self.user.bvn_verified = False
        self.user.save()
        self.pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc", state="idle",
            payload={}, expires_at=router._flow_deadline("idle"))

    def _submit(self):
        """Drive _kyc_submit_identity to the point where the code has just gone out."""
        with patch.object(router, "verify_bvn",
                          return_value={"success": True, "phone": "08099998888"}), \
             patch.object(router, "_kyc_send_identity_otp", return_value=None), \
             patch.object(router, "send_cta_url", return_value={"success": True}) as cta, \
             patch.object(router, "reply"):
            outcome = router._kyc_submit_identity(self.pa, self.user, MSISDN,
                                                  "bvn", VERIFIED_BVN)
        return outcome, cta

    def test_the_face_option_is_offered_beside_the_identity_code(self):
        outcome, cta = self._submit()
        self.assertEqual(outcome, "otp")
        cta.assert_called_once()
        self.assertIn("face.example", str(cta.call_args.args[2]))

    def test_the_code_stays_armed_so_either_proof_still_works(self):
        # Offering the alternative must not cancel the SMS the customer may yet
        # receive — whichever the bank answers first completes the same step.
        outcome, _ = self._submit()
        self.assertEqual(outcome, "otp")

    def test_the_number_never_appears_in_the_chat_body(self):
        _, cta = self._submit()
        self.assertNotIn(VERIFIED_BVN, str(cta.call_args.args[1]))

    def test_without_the_rail_the_code_step_still_proceeds(self):
        with override_settings(WEMA=FACE_OFF), \
             patch.object(router, "verify_bvn",
                          return_value={"success": True, "phone": "08099998888"}), \
             patch.object(router, "_kyc_send_identity_otp", return_value=None), \
             patch.object(router, "send_cta_url") as cta, patch.object(router, "reply"):
            outcome = router._kyc_submit_identity(self.pa, self.user, MSISDN,
                                                  "bvn", VERIFIED_BVN)
        self.assertEqual(outcome, "otp")
        cta.assert_not_called()

@override_settings(WEMA=FACE_ON)
class BvnMethodChoiceTests(TestCase):
    """BVN verification exposes SMS and face before either rail is started."""

    def setUp(self):
        self.user = _user()
        self.user.bvn_verified = self.user.nin_verified = False
        self.user.save(update_fields=["bvn_verified", "nin_verified"])
        self.pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="kyc", state="idle",
            payload={"attempted": ["bvn"]}, expires_at=router._flow_deadline("idle"))

    def test_bvn_step_shows_both_methods(self):
        self.pa.payload["attempted"] = []
        self.pa.save(update_fields=["payload"])
        with patch.object(router, "reply_buttons") as buttons:
            router._kyc_next(self.pa, self.user, MSISDN)
        self.pa.refresh_from_db()
        self.assertEqual(self.pa.state, router.BVN_METHOD_STATE)
        offered = buttons.call_args.args[2]
        self.assertIn(("bvn_sms", "SMS OTP"), offered)
        self.assertIn(("bvn_face", "Face verification"), offered)

    def test_sms_tier1_can_select_nin_without_starting_bvn(self):
        self.pa.payload["attempted"] = []
        self.pa.save(update_fields=["payload"])
        with patch.object(router, "_face_step_available", return_value=False), \
                patch.object(router, "flows_live", return_value=True), \
                patch.object(router.wallet_views, "_wema_funding_enabled", return_value=True), \
                patch.object(router, "reply_buttons") as buttons:
            router._kyc_next(self.pa, self.user, MSISDN)
            self.assertEqual(buttons.call_args.args[2], [
                ("bvn_sms", "SMS OTP"), ("use_nin", "Use NIN instead")])
            router._advance_kyc(self.pa, self.user, MSISDN, "use_nin")
            self.assertEqual(buttons.call_args.args[2], [
                ("nin_sms", "SMS OTP"), ("use_bvn", "Use BVN instead")])
        with patch.object(router, "_send_identity_flow", return_value=True) as flow:
            router._advance_kyc(self.pa, self.user, MSISDN, "nin_sms")
        flow.assert_called_once_with(self.pa, "nin", fallback_state="nin")

    # These two assert on the IN-MEMORY payload, deliberately, and must not go
    # back to refresh_from_db(). Persisting it is _send_identity_flow's job — it
    # calls _touch as its first act, so the token it signs resolves — and these
    # tests mock that collaborator out. Reading back from the DB therefore asserts
    # against a row the mock never wrote, which is what made them fail with
    # KeyError: 'id_method' rather than catching anything real. What _advance_kyc
    # itself owns is the payload it hands to the flow, so that is what is checked.
    def test_face_choice_collects_bvn_for_the_face_rail(self):
        self.pa.state = router.BVN_METHOD_STATE
        self.pa.save(update_fields=["state"])
        with patch.object(router, "_send_identity_flow", return_value=True) as flow:
            router._advance_kyc(self.pa, self.user, MSISDN, "bvn_face")
        self.assertEqual(self.pa.payload["id_method"], "wema_face")
        self.assertEqual(self.pa.payload["id_purpose"], "face")
        flow.assert_called_once_with(self.pa, "bvn", fallback_state=router.FACE_ID_STATE)

    def test_sms_choice_keeps_face_as_an_optional_fallback(self):
        self.pa.state = router.BVN_METHOD_STATE
        self.pa.save(update_fields=["state"])
        self.pa.payload["id_purpose"] = "face"   # a prior face choice being switched away from
        with patch.object(router, "_send_identity_flow", return_value=True) as flow:
            router._advance_kyc(self.pa, self.user, MSISDN, "bvn_sms")
        self.assertEqual(self.pa.payload["id_method"], "sms_otp")
        # Cleared, not merely absent: picking SMS after face must not leave the
        # session pointed at the face rail. Seeding it above is what makes this
        # assertion mean something.
        self.assertNotIn("id_purpose", self.pa.payload)
        flow.assert_called_once_with(self.pa, "bvn", fallback_state="bvn")

    def test_unknown_choice_repeats_the_two_buttons(self):
        self.pa.state = router.BVN_METHOD_STATE
        self.pa.save(update_fields=["state"])
        with patch.object(router, "reply_buttons") as buttons:
            router._advance_kyc(self.pa, self.user, MSISDN, "something else")
        offered = buttons.call_args.args[2]
        self.assertEqual(offered, [
            ("bvn_sms", "SMS OTP"), ("bvn_face", "Face verification"),
            ("use_nin", "Use NIN instead")])


    def test_selected_face_method_never_falls_back_to_sms(self):
        from .flows import _submit_identity
        for kind in ("bvn", "nin"):
            with self.subTest(kind=kind):
                self.pa.payload.update({"id_kind": kind, "id_purpose": "face"})
                with patch.object(router, "_send_identity_face_option", return_value=True) as face, \
                     patch.object(router, "_kyc_submit_identity") as sms:
                    response = _submit_identity(self.pa, {"number": VERIFIED_BVN})
                face.assert_called_once_with(self.pa, self.user, MSISDN, kind,
                                             VERIFIED_BVN, account_setup=False)
                sms.assert_not_called()
                self.assertIn("secure face link", response["data"]["message"])
                self.user.refresh_from_db()
                self.assertFalse(self.user.bvn_verified)
                self.assertFalse(self.user.nin_verified)

    def test_nin_verified_customer_does_not_repeat_bvn_for_tier1(self):
        self.user.nin_verified = True
        self.user.save(update_fields=["nin_verified"])
        self.assertEqual(router._kyc_outstanding(self.user), [])
        self.user.refresh_from_db()
        self.assertTrue(self.user.nin_verified)
        self.assertIn("✅ NIN", router._kyc_status_lines(self.user))

    def test_verified_bvn_completes_tier1_without_requesting_nin(self):
        self.user.bvn_verified = True
        self.user.nin_verified = False
        self.user.save(update_fields=["bvn_verified", "nin_verified"])
        self.assertEqual(router._kyc_outstanding(self.user), [])
        self.assertIn("✅ BVN", router._kyc_status_lines(self.user))
        with patch.object(router, "reply_buttons") as buttons:
            router._start_kyc(self.user, MSISDN)
        self.assertIn("✅ Tier 1 · Phone number and BVN", buttons.call_args.args[1])
        self.assertEqual(PendingAction.objects.get(user=self.user).state, router.KYC_UPGRADE_STATE)

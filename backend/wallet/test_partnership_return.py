"""Restore both channels while collection liabilities remain isolated."""
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from accounts.models import IdentityProof, hash_identifier

from utility.providers import partnership_new_business_allowed, _partnership_reference_blocked
from wallet.models import Transaction, Wallet
from wallet.services import (LimitExceeded, biller_source_for_transaction, customer_funding_account,
    debit, settle_or_refund, wallet_balance_payload, wallet_expected_balance)
from wallet.tests import make_user
from wallet.partnership import first_partnership_setup, legacy_funding_blockers
from wallet.funding_test_fixtures import funding_hold
from whatsapp import router


@override_settings(BANK_ACCOUNT_PROVIDER="partnership", WEMA_PARTNERSHIP_MODE="active",
                   WEMA_BILLER_MODE="active")
class PartnershipReturnTests(TestCase):
    def setUp(self):
        self.user, self.token = make_user("08099990106", "return@example.test", balance="1000", tier=3)
        self.wallet = Wallet.objects.get(user=self.user)
        self.wallet.account_number = "0459999106"
        self.wallet.account_name = "Ada Eze"
        self.wallet.bank_name = "Wema Bank"
        self.wallet.save()


    def response(self, path):
        result = self.client.post(path, json.dumps({"access_token": self.token}), content_type="application/json")
        self.assertEqual(result.status_code, 200)
        return result.json()

    def test_zero_exposure_restores_original_account_in_app_and_whatsapp(self):
        self.assertTrue(partnership_new_business_allowed(self.user))
        for path in ("/api/wallet/account/", "/api/wallet_balance/"):
            state = self.response(path)
            self.assertEqual(state["provider"], "partnership")
            self.assertEqual(state["account_number"], self.wallet.account_number)
            self.assertTrue(state["transfers_available"])
            self.assertTrue(state["bill_payments_available"])
        with patch.object(router, "reply") as reply:
            router._do_add_money(self.user, "2348099990106")
            router._do_account_details(self.user, "2348099990106")
        text = " ".join(call.args[1] for call in reply.call_args_list)
        self.assertIn(self.wallet.account_number, text)
        self.assertEqual(wallet_expected_balance(self.user.pk), Decimal("1000"))

    def test_zero_exposure_reserves_partnership_bill_source_and_transfer(self):
        bill = debit(self.user, "100", "Airtime — MTN")
        self.assertEqual(biller_source_for_transaction(bill.reference, amount="100"), self.wallet.account_number)
        transfer = debit(self.user, "100", "Transfer to Ada")
        self.assertFalse(_partnership_reference_blocked(transfer.reference, self.wallet.account_number))
        self.assertTrue(_partnership_reference_blocked(transfer.reference, "7110000106"))

    def test_retained_credit_closes_both_spend_paths_without_reclassification(self):
        before = Transaction.objects.count()
        funding_hold(self.user, "100")
        self.assertEqual(Transaction.objects.count(), before + 1)
        self.assertEqual(legacy_funding_blockers(self.user), ["legacy_balance"])
        for service in ("Transfer to Ada", "Airtime — MTN"):
            with self.subTest(service=service), self.assertRaises(LimitExceeded):
                debit(self.user, "1", service)
        self.assertEqual(wallet_expected_balance(self.user.pk), Decimal("1100"))
        self.assertEqual(wallet_balance_payload(self.user)["available_balance"], Decimal("0"))
        state = self.response("/api/wallet/account/")
        self.assertEqual(state["account_setup_state"], "legacy_funding_review")
        self.assertEqual(state["account_number"], "")
        self.assertFalse(state["transfers_available"])
        for handler in (router._do_add_money, router._do_account_details, router._start_add_account, router._start_kyc):
            with self.subTest(handler=handler.__name__), patch.object(router, "reply") as reply:
                handler(self.user, "2348099990106")
                self.assertTrue(reply.called, handler.__name__)
                self.assertIn("balance review", reply.call_args.args[1])
                self.assertNotIn(self.wallet.account_number, reply.call_args.args[1])



    def test_restore_policy_never_overrides_archive_or_vas_selection(self):
        for values in ({"WEMA_PARTNERSHIP_MODE": "archive"}, {"WEMA_PARTNERSHIP_MODE": "disabled"}):
            with self.subTest(values=values), override_settings(**values):
                self.assertFalse(partnership_new_business_allowed(self.user))



    def independent_identity(self):
        self.wallet.account_number = ""
        self.wallet.save(update_fields=["account_number"])
        self.user.bvn_hash = hash_identifier("12345678901")
        self.user.save(update_fields=["bvn_hash"])
        IdentityProof.objects.create(user=self.user, identity_type="bvn",
            identity_hash=self.user.bvn_hash, source=IdentityProof.IDENTITY_PROVIDER_OTP,
            provider_reference="independent-otp-proof", verified_name="Ada Eze")

    def test_independently_verified_customer_can_start_first_partnership_otp_in_app(self):
        self.independent_identity()
        self.assertTrue(first_partnership_setup(self.user))
        self.assertTrue(customer_funding_account(self.user)["partnership_setup_required"])
        with patch("utility.wema.create_wallet_request", return_value={
                "success": True, "tracking_id": "first-partnership-otp"}) as create:
            result = self.client.post("/api/wallet/account/create/", json.dumps({
                "access_token": self.token, "bvn": "12345678901"}), content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertTrue(result.json()["otp_required"])
        create.assert_called_once()
        self.assertFalse(first_partnership_setup(self.user))
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)
        self.assertEqual(self.response("/api/wallet/account/")["tracking_id"], "first-partnership-otp")

    def test_independently_verified_whatsapp_setup_uses_bank_otp_without_false_recovery(self):
        from whatsapp.models import PendingAction
        self.independent_identity()
        with patch.object(router, "reply"), patch.object(router, "attach_existing_bank_account") as recover, \
                patch.object(router.wallet_views, "_wema_funding_enabled", return_value=True):
            router._start_add_account(self.user, "2348099990106")
        recover.assert_not_called()
        pa = PendingAction.objects.get(user=self.user)
        pa.payload = {"id_type": "bvn"}
        pa.save(update_fields=["payload"])
        with patch.object(router, "reply"), patch.object(router, "_send_account_otp_flow", return_value=True), \
                patch.object(router, "_send_identity_face_option") as face, \
                patch("utility.wema.create_wallet_request", return_value={
                    "success": True, "tracking_id": "wa-first-partnership-otp"}) as create:
            outcome = router._account_submit_identity(pa, self.user, pa.msisdn, "12345678901", in_flow=True)
        self.assertEqual(outcome, "otp")
        create.assert_called_once()
        face.assert_not_called()

    def prior_attempt(self, **values):
        from wallet.models import WemaProvisioningAttempt
        return WemaProvisioningAttempt.objects.create(**{
            "user": self.user, "tracking_id": "prior", "identity_type": "bvn",
            "identity_hash": self.user.bvn_hash,
            "expires_at": timezone.now() - timedelta(minutes=1), **values})

    def test_a_code_the_bank_accepted_keeps_verified_identity_on_recovery_path(self):
        """The bank may hold an account for it: never ask for another one."""
        self.independent_identity()
        self.prior_attempt(status="verified", otp_verified_at=timezone.now() - timedelta(minutes=2))
        self.assertFalse(first_partnership_setup(self.user))
        for path in ("/api/wallet/account/create/", "/api/wallet/wema/create/"):
            with self.subTest(path=path), patch("utility.wema.create_wallet_request") as create, \
                    patch("wallet.views._wema_funding_enabled", return_value=True):
                result = self.client.post(path, json.dumps({
                    "access_token": self.token, "bvn": "12345678901"}), content_type="application/json")
                self.assertEqual(result.status_code, 409)
                create.assert_not_called()

    def test_a_code_that_ran_out_unused_does_not_close_the_sms_route(self):
        """Nothing was opened for it, so the customer may ask for a new code. The
        bank is still asked first, in case its answer to an earlier try was lost."""
        self.independent_identity()
        self.prior_attempt()
        self.assertTrue(first_partnership_setup(self.user))
        self.assertTrue(customer_funding_account(self.user)["partnership_setup_required"])
        for path in ("/api/wallet/account/create/", "/api/wallet/wema/create/"):
            with self.subTest(path=path), \
                    patch("wallet.views._wema_funding_enabled", return_value=True), \
                    patch("wallet.views.attach_existing_bank_account",
                          return_value=(None, "not found")) as readback, \
                    patch("utility.wema.create_wallet_request", return_value={
                        "success": True, "tracking_id": "second-code"}) as create:
                result = self.client.post(path, json.dumps({
                    "access_token": self.token, "bvn": "12345678901"}), content_type="application/json")
                self.assertEqual(result.status_code, 200, result.content)
                self.assertTrue(result.json()["otp_required"])
                readback.assert_called_once_with(self.user, using_bvn=True)
                create.assert_called_once()
            self.user.wema_provisioning_attempts.filter(tracking_id="second-code").delete()

    def test_an_account_from_an_unfinished_try_is_attached_not_opened_twice(self):
        self.independent_identity()
        self.prior_attempt()

        def found(user, *, using_bvn):
            self.wallet.account_number = "0459999106"
            self.wallet.save(update_fields=["account_number"])
            return self.wallet, "found"

        with patch("wallet.views.attach_existing_bank_account", side_effect=found), \
                patch("utility.wema.create_wallet_request") as create:
            result = self.client.post("/api/wallet/account/create/", json.dumps({
                "access_token": self.token, "bvn": "12345678901"}), content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertTrue(result.json()["already"])
        self.assertEqual(result.json()["account_number"], "0459999106")
        create.assert_not_called()

    def test_bank_accepted_otp_remains_processing_despite_prior_independent_verification(self):
        from wallet.models import WemaProvisioningAttempt
        self.independent_identity()
        attempt = WemaProvisioningAttempt.objects.create(user=self.user, tracking_id="accepted-first-bank-otp",
            identity_type="bvn", identity_hash=self.user.bvn_hash,
            expires_at=timezone.now() + timedelta(minutes=5))
        attempt.otp_verified_at = timezone.now()
        attempt.save(update_fields=["otp_verified_at"])
        state = self.response("/api/wallet/account/")
        self.assertEqual(state["account_setup_state"], "processing")
        self.assertFalse(state["otp_required"])
        with patch("wallet.views.attach_existing_bank_account", return_value=(None, "pending")):
            response = self.client.post("/api/wallet/account/create/", json.dumps({
                "access_token": self.token}), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["pending"])
        self.assertIn("still processing", response.json()["message"])
        self.assertNotIn("contact support", response.json()["message"])
        with patch.object(router, "reply") as reply, \
                patch.object(router, "attach_existing_bank_account") as recover, \
                patch.object(router.wallet_views, "_wema_funding_enabled", return_value=True):
            router._start_add_account(self.user, "2348099990106")
        recover.assert_not_called()
        self.assertIn("still processing", reply.call_args.args[1])

    def test_first_bank_setup_still_requires_matching_retained_identity(self):
        self.independent_identity()
        with patch("utility.wema.create_wallet_request") as create:
            result = self.client.post("/api/wallet/account/create/", json.dumps({
                "access_token": self.token, "bvn": "10987654321"}), content_type="application/json")
        self.assertEqual(result.status_code, 409)
        create.assert_not_called()

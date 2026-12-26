"""Tests for Wema/ALAT wallet funding — the OTP provisioning endpoints and the
credit-reconciliation poller (ALAT has no inbound-credit webhook).

- Provisioning: create -> verify-otp mints + persists a NUBAN with a WEMA
  account_reference (mock flow, PAYMENT_PROVIDER=wema).
- Reconcile: reconcile_wema credits an inbound (creditType=='Credit') deposit
  once, is idempotent across re-polls, and ignores debits / zero rows.
"""
import json
import importlib
from datetime import date, timedelta
from io import StringIO
from decimal import Decimal
from unittest.mock import ANY, patch

from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.models import hash_identifier
from wallet.models import (
    ReversalEvidence,
    ReversalEvidenceObservation,
    ReversalEvidenceResolution,
    Transaction,
    Wallet,
    WemaFaceSession,
    WemaProvisioningAttempt,
)
from wallet.services import apply_wema_credit, wema_account_reference
from wallet import selfie_fixtures as fx
from wallet.tests import make_transaction_at, make_user


def _tx(ref, amount, credit=True, **extra):
    row = {"referenceId": ref, "amount": amount,
           "date": timezone.now().isoformat(),
           "creditType": "Credit" if credit else "Debit",
           "status": extra.get("status", "Successfull"),
           "narration": extra.get("narration", "Transfer in"),
           "sender": extra.get("sender", "GTBANK / JOHN")}
    # Production funding is fail-closed: only Wema's documented (and misspelled)
    # terminal status is settled. Tests pass status explicitly for Pending/Failed/
    # blank guards; ordinary fixtures model a settled provider row by default.
    return row


@override_settings(PAYMENT_PROVIDER="wema")
class WemaWalletProvisioningTests(TestCase):
    def setUp(self):
        self.client = Client()
        # Provisioning is what verifies the identity here, so it must start unset.
        self.user, self.token = make_user("08030000123", "w@zitch.app",
                                          identity_verified=False)

    def _post(self, path, payload):
        return self.client.post(path, data=json.dumps({**payload, "access_token": self.token}),
                                content_type="application/json")

    def test_the_otp_is_never_attributed_to_the_users_own_phone(self):
        """The reported NIN bug: the code goes to the phone on the IDENTITY record.

        ALAT validates the NIN against NIMC (the BVN against the BVN register) and
        SMSes its consent code to the line held there — never to the number the
        customer registered with Zitch. The old response defaulted
        ``otp_destination`` to ``user.phone``, so every client dutifully told the
        customer to watch a handset that by design receives nothing, and the NIN
        step read as though it were asking for a BVN code.

        So: never the account phone, and the identity is named explicitly.
        """
        for field, digits, kind in (("nin", "12345678901", "nin"),
                                    ("bvn", "22222222222", "bvn")):
            with self.subTest(identity=kind):
                user, token = make_user(f"0803000{digits[:4]}", f"{kind}@zitch.app",
                                        identity_verified=False)
                body = self.client.post(
                    "/api/wallet/wema/create/",
                    data=json.dumps({field: digits, "access_token": token}),
                    content_type="application/json").json()
                self.assertTrue(body["success"])
                self.assertNotEqual(body["otp_destination"], user.phone)
                self.assertEqual(body["otp_destination"], "")
                self.assertEqual(body["otp_destination_kind"], kind)
                self.assertIn(kind.upper(), body["message"])
                self.assertIn("registered on it", body["message"])

    def test_resend_says_the_code_returns_to_the_same_registered_line(self):
        """A resend cannot redirect the code, so it must not promise a fresh one
        'to your phone' — that is what keeps a customer retrying a rail that
        cannot reach them instead of taking the face route."""
        tracking = self._post("/api/wallet/wema/create/",
                              {"nin": "12345678901"}).json()["tracking_id"]
        body = self._post("/api/wallet/wema/resend-otp/",
                          {"tracking_id": tracking}).json()
        self.assertTrue(body["success"])
        self.assertEqual(body["otp_destination_kind"], "nin")
        self.assertNotIn(self.user.phone, body["message"])
        self.assertIn("NIN", body["message"])

    def test_reused_nin_attempt_never_claims_the_zitch_phone(self):
        first = self._post("/api/wallet/wema/create/", {"nin": "12345678901"}).json()
        second = self._post("/api/wallet/wema/create/", {"nin": "12345678901"}).json()
        self.assertEqual(second["tracking_id"], first["tracking_id"])
        self.assertEqual(second["otp_destination"], "")
        self.assertEqual(second["otp_destination_kind"], "nin")
        self.assertNotIn(self.user.phone, second["message"])

    def test_otp_flow_provisions_wema_account(self):
        r1 = self._post("/api/wallet/wema/create/", {"bvn": "22222222222"})
        self.assertEqual(r1.status_code, 200)
        b1 = r1.json()
        self.assertTrue(b1["success"])
        self.assertTrue(b1["tracking_id"])
        self.assertTrue(b1["using_bvn"])

        r2 = self._post("/api/wallet/wema/verify-otp/",
                        {"otp": "123456", "tracking_id": b1["tracking_id"],
                         "using_bvn": True, "bvn": "22222222222"})
        self.assertEqual(r2.status_code, 200)
        b2 = r2.json()
        self.assertTrue(b2["success"])
        self.assertTrue(b2["account_number"])

        w = Wallet.objects.get(user=self.user)
        self.assertEqual(w.account_number, b2["account_number"])
        self.assertEqual(w.account_reference, wema_account_reference(self.user))
        # The server-bound BVN lifts KYC; the echoed legacy field is not trusted.
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)

    def test_provisioned_account_name_falls_back_to_registered_name(self):
        # If the provider hands back an account with no holder name, the wallet must
        # still persist a name — the customer's registered legal name — so the
        # funding card is never nameless (which would block a bank transfer).
        r1 = self._post("/api/wallet/wema/create/", {"bvn": "22222222222"})
        tracking = r1.json()["tracking_id"]
        with patch("utility.wema.get_account_details",
                   return_value={"success": True, "account_number": "9911223344",
                                 "account_name": "   ", "bank_name": "Wema Bank"}):
            r2 = self._post("/api/wallet/wema/verify-otp/",
                            {"otp": "123456", "tracking_id": tracking,
                             "using_bvn": True, "bvn": "22222222222"})
        self.assertEqual(r2.status_code, 200)
        w = Wallet.objects.get(user=self.user)
        self.assertEqual(w.account_number, "9911223344")
        self.assertEqual(w.account_name, self.user.get_full_name())  # "Ada Eze"

    def test_verify_requires_otp_and_tracking(self):
        r = self._post("/api/wallet/wema/verify-otp/", {"otp": "", "tracking_id": ""})
        self.assertEqual(r.status_code, 400)
        self.assertIn("OTP", r.json()["message"])

    def test_resend_otp_ok(self):
        tracking = self._post("/api/wallet/wema/create/",
                              {"bvn": "22222222222"}).json()["tracking_id"]
        r = self._post("/api/wallet/wema/resend-otp/",
                       {"tracking_id": tracking, "using_bvn": False})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["success"])

    def test_resend_does_not_replace_an_accepted_code_awaiting_account(self):
        tracking = self._post("/api/wallet/wema/create/",
                              {"bvn": "22222222222"}).json()["tracking_id"]
        WemaProvisioningAttempt.objects.filter(user=self.user, tracking_id=tracking).update(
            otp_verified_at=timezone.now(), expires_at=timezone.now() - timedelta(minutes=1))
        with patch("utility.wema.resend_wallet_otp") as resend:
            result = self._post("/api/wallet/wema/resend-otp/", {"tracking_id": tracking})
        self.assertEqual(result.status_code, 202)
        self.assertTrue(result.json()["pending"])
        self.assertFalse(result.json()["otp_required"])
        resend.assert_not_called()

    def test_malformed_onboarding_codes_do_not_reach_the_bank(self):
        with patch("utility.wema.validate_wallet_otp") as validate, \
                patch("utility.wema.resend_wallet_otp") as resend:
            result = self._post("/api/wallet/wema/verify-otp/",
                                {"otp": 123456, "tracking_id": "tracking"})
            self.assertEqual(result.status_code, 400)
            result = self._post("/api/wallet/wema/resend-otp/", {"tracking_id": ["tracking"]})
            self.assertEqual(result.status_code, 400)
        validate.assert_not_called()
        resend.assert_not_called()

    def test_initiation_persists_only_a_keyed_identity_binding(self):
        raw = "22222222222"
        tracking = self._post("/api/wallet/wema/create/", {"bvn": raw}).json()["tracking_id"]
        attempt = WemaProvisioningAttempt.objects.get(user=self.user, tracking_id=tracking)
        self.assertEqual(attempt.identity_type, WemaProvisioningAttempt.BVN)
        self.assertEqual(attempt.identity_hash, hash_identifier(raw))
        self.assertEqual(attempt.identity_last4, "2222")
        self.assertNotEqual(attempt.identity_hash, raw)

    def test_restarting_active_flow_reuses_tracking_without_reusing_identity_at_wema(self):
        first = self._post("/api/wallet/wema/create/", {"bvn": "22222222222"})
        with patch("utility.wema.create_wallet_request") as start:
            second = self._post("/api/wallet/wema/create/", {"bvn": "22222222222"})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["tracking_id"], first.json()["tracking_id"])
        start.assert_not_called()

    def test_otp_cannot_be_used_to_verify_a_different_identity(self):
        tracking = self._post("/api/wallet/wema/create/",
                              {"bvn": "22222222222"}).json()["tracking_id"]
        response = self._post("/api/wallet/wema/verify-otp/", {
            "otp": "123456", "tracking_id": tracking, "using_bvn": False,
            "bvn": "33333333333",
        })
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertFalse(self.user.nin_verified)

    def test_verify_uses_server_bound_type_and_needs_no_identity_echo(self):
        tracking = self._post("/api/wallet/wema/create/",
                              {"nin": "12345678901"}).json()["tracking_id"]
        with patch("utility.wema.validate_wallet_otp", return_value={"success": True}) as validate:
            response = self._post("/api/wallet/wema/verify-otp/", {
                "otp": "123456", "tracking_id": tracking, "using_bvn": True,
            })
        self.assertEqual(response.status_code, 200)
        validate.assert_called_once_with(self.user.phone, "123456", tracking, bvn=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.nin_verified)
        self.assertEqual(self.user.nin_hash, hash_identifier("12345678901"))

    def test_identity_already_owned_by_another_user_is_rejected_before_wema(self):
        other, _ = make_user("08030000124", "other-wema@zitch.app")
        other.set_bvn("22222222222")
        other.bvn_verified = True
        other.save(update_fields=["bvn_hash", "bvn_last4", "bvn_verified"])
        with patch("utility.wema.create_wallet_request") as start:
            response = self._post("/api/wallet/wema/create/", {"bvn": "22222222222"})
        self.assertEqual(response.status_code, 409)
        start.assert_not_called()

    # --- The identity gate on an account the bank's callback provisioned first ---
    #
    # ALAT has no standalone BVN/NIN lookup, so the name match during provisioning IS
    # the identity check: the tier only lifts when the holder name the BANK returns
    # matches the registered name. When the Account Creation callback lands before the
    # customer finishes the OTP step — the common ordering — verify-otp used to
    # name-match against wallet.account_name. But provision_wema_account stores the
    # user's own registered name whenever the bank sent a blank nubanName, so that
    # compared the value to itself and passed unconditionally. These pin the fix: the
    # name is fetched from the bank by NUBAN, and a real mismatch holds the tier.

    def _verify_after_callback(self, kyc_status):
        """Run the real interleaving: the customer starts the OTP flow, the bank's
        Account Creation callback provisions the NUBAN with a blank nubanName while
        they are reading the SMS, and then they submit the code.

        Order matters — /create/ short-circuits once an account exists, so the
        tracking id has to be taken before the callback lands.
        """
        from wallet.services import provision_wema_account
        tracking = self._post("/api/wallet/wema/create/",
                              {"bvn": "22222222222"}).json()["tracking_id"]
        wallet, outcome = provision_wema_account(
            self.user, account_number="9911223344", account_name="",
            bank_name="Wema Bank", source="callback")
        self.assertEqual(outcome, "provisioned")
        # The stored name is our own fallback, so it is worthless as evidence —
        # matching it against the registered name can only ever pass.
        self.assertEqual(wallet.account_name, self.user.get_full_name())
        # wema_live gates the name match, so it has to be on — which also routes OTP
        # validation down the live path, hence the stub.
        with patch("utility.wema.wema_live", return_value=True), \
             patch("utility.wema.validate_wallet_otp", return_value={"success": True}), \
             patch("utility.wema.get_kyc_status", return_value=kyc_status):
            return self._post("/api/wallet/wema/verify-otp/",
                              {"otp": "123456", "tracking_id": tracking,
                               "using_bvn": True, "bvn": "22222222222"})

    def test_callback_provisioned_account_matches_the_name_the_bank_holds(self):
        r = self._verify_after_callback({"success": True, "name": "EZE ADA CHIDINMA"})
        self.assertEqual(r.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)   # bank's name matches -> tier lifts

    def test_callback_provisioned_account_holds_tier_on_a_real_mismatch(self):
        # Same request, but the NUBAN belongs to someone else at the bank. Before the
        # fix this lifted the tier: the comparison never saw this name at all.
        r = self._verify_after_callback({"success": True, "name": "JOHN DOE"})
        self.assertEqual(r.status_code, 200)
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        self.assertEqual(self.user.tier, 1)       # unchanged, held for review

    def test_unreadable_bank_name_keeps_accepted_otp_processing(self):
        r = self._verify_after_callback({"success": False})
        self.assertEqual(r.status_code, 202)
        self.assertTrue(r.json()["pending"])
        self.assertFalse(r.json()["otp_required"])
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)

    def test_account_create_starts_otp_flow_on_wema(self):
        # The app's existing "Get my account" endpoint must drive the Wema OTP
        # round-trip (Wema is the sole funding rail).
        r = self._post("/api/wallet/account/create/", {"bvn": "22222222222"})
        self.assertEqual(r.status_code, 200)
        b = r.json()
        self.assertTrue(b["success"])
        self.assertTrue(b["otp_required"])
        self.assertTrue(b["tracking_id"])
        self.assertTrue(b["using_bvn"])

    def test_verified_bvn_without_nuban_can_start_nin_otp(self):
        """A verified BVN must not dead-end the independent NIN account rail.

        When Wema has not returned the BVN-created NUBAN, the customer can use
        the NIN product instead. This must issue a NIN-bound OTP and must never
        ask for the already-verified BVN again.
        """
        self.user.set_bvn("22222222222")
        self.user.bvn_verified = True
        self.user.save(update_fields=["bvn_hash", "bvn_last4", "bvn_verified"])

        # In production this is the provider read-back. Simulate the reported
        # state: Wema has not made the BVN account visible yet.
        with patch("utility.wema.get_account_details",
                   return_value={"success": False, "message": "not found"}):
            response = self._post(
                "/api/wallet/wema/create/",
                {"nin": "12345678901"},
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["otp_required"])
        self.assertFalse(body["using_bvn"])
        self.assertEqual(body["otp_destination_kind"], "nin")
        self.assertIn("NIN", body["message"])
        self.assertNotIn("enter your BVN", body["message"])

    def test_existing_account_reuses_pending_identity_otp(self):
        tracking = self._post("/api/wallet/wema/create/",
                              {"bvn": "22222222222"}).json()["tracking_id"]
        wallet = Wallet.objects.get(user=self.user)
        wallet.account_number = "0123456789"
        wallet.account_name = "ADA EZE"
        wallet.bank_name = "Wema Bank"
        wallet.save(update_fields=["account_number", "account_name", "bank_name"])

        r = self._post("/api/wallet/wema/create/", {"bvn": "22222222222"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["otp_required"])
        self.assertEqual(body["tracking_id"], tracking)

    def test_existing_account_requires_combined_bank_upgrade_for_new_identity(self):
        wallet = Wallet.objects.get(user=self.user)
        wallet.account_number = "0123456789"
        wallet.account_name = "ADA EZE"
        wallet.bank_name = "Wema Bank"
        wallet.bank_tier = 1
        wallet.save(update_fields=["account_number", "account_name", "bank_name", "bank_tier"])
        r = self._post("/api/wallet/wema/create/", {"bvn": "22222222222"})

        self.assertEqual(r.status_code, 409)
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)
        body = r.json()
        self.assertTrue(body["upgrade_required"])
        # Refused WITHOUT asking the bank for an OTP it cannot issue. Requesting
        # one and refusing afterwards is the production defect: the customer has
        # already handed over the number by the time they are told it is no good.
        self.assertNotIn("tracking_id", body)
        # Durable, so no surface re-asks for an identity that cannot be submitted.
        wallet.refresh_from_db()
        self.assertTrue(wallet.identity_upgrade_required)
        # Customer-facing copy: it must name a step the customer can take, and
        # must not leak the provider's own request vocabulary.
        message = body["message"]
        self.assertIn("Verify identity", message)
        for jargon in ("Wallet Service OTP", "NUBAN", "Tier 2", "existing-account upgrade"):
            self.assertNotIn(jargon, message)

    def test_existing_account_recovery_rejects_bank_name_mismatch(self):
        wallet = Wallet.objects.get(user=self.user)
        wallet.account_number = "0123456789"
        wallet.account_name = "ADA EZE"
        wallet.bank_name = "Wema Bank"
        wallet.save(update_fields=["account_number", "account_name", "bank_name"])
        with patch("utility.wema.get_kyc_status",
                   return_value={"success": True, "name": "JOHN DOE", "tier": 1}), \
             patch("utility.wema.wema_live", return_value=True):
            r = self._post("/api/wallet/wema/create/", {"bvn": "22222222222"})

        self.assertEqual(r.status_code, 409)
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)

    @patch("utility.wema.upgrade_tier2", return_value={"success": True, "raw": {"message": "ok"}})
    @patch("utility.wema.get_kyc_status", return_value={
        "success": True, "tier": "Tier 2", "name": "ADA EZE"})
    def test_existing_account_combined_upgrade_marks_bvn_nin_and_face(
            self, _sync, mock_upgrade):
        wallet = Wallet.objects.get(user=self.user)
        wallet.account_number = "0123456789"
        wallet.account_name = "ADA EZE"
        wallet.bank_name = "Wema Bank"
        wallet.save(update_fields=["account_number", "account_name", "bank_name"])
        selfie = fx.selfie_b64()
        with fx.detector():
            r = self._post("/api/wallet/wema/upgrade-tier2/", {
                "bvn": "22222222222",
                "nin": "12345678901",
                "live_image": selfie,
            })
        self.assertEqual(r.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.bvn_verified)
        self.assertTrue(self.user.nin_verified)
        self.assertTrue(self.user.face_verified)
        mock_upgrade.assert_called_once_with(
            "0123456789", bvn="22222222222", nin="12345678901",
            live_image=selfie, late=ANY)

    @patch("utility.wema.upgrade_tier2")
    def test_existing_account_upgrade_without_ids_or_photo_never_reaches_wema(self, mock_upgrade):
        wallet = Wallet.objects.get(user=self.user)
        wallet.account_number = "0123456789"
        wallet.save(update_fields=["account_number"])
        # Wema's Tier 2 needs both BVN and NIN with the photo.
        r = self._post("/api/wallet/wema/upgrade-tier2/", {"live_image": "c3RpbGwtcGhvdG8="})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], "identity_required")
        # No photo at all.
        r = self._post("/api/wallet/wema/upgrade-tier2/", {"bvn": "22222222222", "nin": "12345678901"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["code"], "selfie_missing")
        self.assertIn("selfie", r.json()["message"].lower())
        mock_upgrade.assert_not_called()


@override_settings(PAYMENT_PROVIDER="wema")
class WemaAlatFundingTests(TestCase):
    """Fund from the user's own ALAT account (Pay with Bank Account) + NUBAN statement."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08030000321", "alat@zitch.app")

    def _post(self, path, payload):
        return self.client.post(path, data=json.dumps({**payload, "access_token": self.token}),
                                content_type="application/json")

    def test_statement_returns_normalized_rows(self):
        w = Wallet.objects.get(user=self.user)
        w.account_number = "0155500011"
        w.save(update_fields=["account_number"])
        with patch("utility.wema.get_transactions", return_value={"success": True, "transactions": [
                {"referenceId": "D1", "amount": "2500", "creditType": "Credit", "status": "Successfull",
                 "narration": "in", "transactionDate": "2026-07-01"}]}):
            r = self._post("/api/wallet/statement/", {})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["account_number"], "0155500011")
        self.assertEqual(body["transactions"][0]["reference"], "D1")
        self.assertTrue(body["transactions"][0]["is_credit"])

    def test_statement_keeps_to_the_dates_asked_for(self):
        # The bank is asked a week past `to`. A row that happened after `to` is
        # left out; a Saturday deposit the bank dated on Monday stays in.
        w = Wallet.objects.get(user=self.user)
        w.account_number = "0155500011"
        w.save(update_fields=["account_number"])
        rows = [
            {"referenceId": "SAT", "amount": "21000", "creditType": "Credit", "status": "Default",
             "date": "2026-11-16T00:00:00", "transactionDate": "14 Nov 2026"},
            {"referenceId": "LATER", "amount": "50", "creditType": "Debit", "status": "Default",
             "date": "2026-11-17T09:00:00", "transactionDate": "17 Nov 2026"},
            {"referenceId": "FRI", "amount": "2000", "creditType": "Credit", "status": "Default",
             "date": "2026-11-13T18:52:48", "transactionDate": "13 Nov 2026"},
        ]
        with patch("utility.wema.get_transactions",
                   return_value={"success": True, "transactions": rows}) as history:
            r = self._post("/api/wallet/statement/", {"from": "2026-11-13", "to": "2026-11-14"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(history.call_args.args[1:], ("2026-11-13", "2026-11-14"))
        self.assertEqual([row["reference"] for row in r.json()["transactions"]], ["SAT", "FRI"])

    def test_the_default_statement_ends_on_the_lagos_day(self):
        # 00:30 in Lagos on 15 November is still 14 November in UTC. A deposit
        # made at 00:10 must be on the default statement, not cut off as later
        # than a UTC `to`.
        w = Wallet.objects.get(user=self.user)
        w.account_number = "0155500011"
        w.save(update_fields=["account_number"])
        row = {"referenceId": "AFTER-MIDNIGHT", "amount": "500", "creditType": "Credit",
               "status": "Default", "date": "2026-11-16T00:00:00", "transactionDate": "15 Nov 2026"}
        with patch("django.utils.timezone.localdate", return_value=date(2026, 11, 15)), \
                patch("utility.wema.get_transactions",
                      return_value={"success": True, "transactions": [row]}) as history:
            r = self._post("/api/wallet/statement/", {})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(history.call_args.args[1:], ("2026-10-16", "2026-11-15"))
        self.assertEqual([row["reference"] for row in r.json()["transactions"]], ["AFTER-MIDNIGHT"])

    def test_statement_needs_account(self):
        r = self._post("/api/wallet/statement/", {})
        self.assertEqual(r.status_code, 404)


@override_settings(PAYMENT_PROVIDER="wema")
class WemaAsyncAccountRecoveryTests(TestCase):
    """A delayed/missed bank callback must not strand a completed verification."""

    def _run(self, account):
        with patch("utility.wema.get_account_details", return_value=account), \
             patch("utility.wema.lift_debit_restriction",
                   return_value={"success": True}), \
             patch("utility.wema.get_transactions",
                   return_value={"success": True, "transactions": []}):
            call_command("reconcile_wema", "--account-recovery-limit=20")

    def test_recovers_account_after_successful_face_session(self):
        user, _ = make_user("08030000881", "face-recover@zitch.app")
        WemaFaceSession.objects.create(
            user=user, state="face-recovery-1", identity_type=WemaFaceSession.BVN,
            identity_hash=hash_identifier("22222222222"),
            correlation_id="COR-RECOVER-1", status=WemaFaceSession.VERIFIED,
            expires_at=timezone.now() + timedelta(minutes=10))
        self._run({"success": True, "account_number": "0123456701",
                   "account_name": "ADA EZE", "bank_name": "Wema Bank"})
        # 2 Dec 2026: a verified customer whose callback never came is read back
        # from the bank and attached on a holder-name match, with an opening review
        # because the account may predate this wallet.
        wallet = Wallet.objects.get(user=user)
        self.assertEqual(wallet.account_number, "0123456701")
        from wallet.models import BankHistoryCheckpoint
        self.assertTrue(BankHistoryCheckpoint.objects.get(wallet=wallet).opening_review_required)

    def test_a_verified_customer_is_not_given_an_account_in_another_name(self):
        user, _ = make_user("08030000883", "face-mismatch@zitch.app")
        WemaFaceSession.objects.create(
            user=user, state="face-recovery-3", identity_type=WemaFaceSession.BVN,
            identity_hash=hash_identifier("22222222223"),
            correlation_id="COR-RECOVER-3", status=WemaFaceSession.VERIFIED,
            expires_at=timezone.now() + timedelta(minutes=10))
        self._run({"success": True, "account_number": "0123456703",
                   "account_name": "BOLA ADE", "bank_name": "Wema Bank"})
        self.assertEqual(Wallet.objects.get(user=user).account_number, "")

    def test_recovers_account_after_accepted_otp_returned_pending(self):
        user, _ = make_user("08030000882", "otp-recover@zitch.app",
                            identity_verified=False)
        attempt = WemaProvisioningAttempt.objects.create(
            user=user, tracking_id="otp-recovery-1",
            identity_type=WemaProvisioningAttempt.NIN,
            identity_hash=hash_identifier("12345678901"), identity_last4="8901",
            expires_at=timezone.now() + timedelta(minutes=10))
        self._run({"success": True, "account_number": "0123456702",
                   "account_name": "ADA EZE", "bank_name": "Wema Bank"})
        # Same as above. The attempt stays open rather than being closed off a
        # lookup the sweep no longer performs.
        self.assertEqual(Wallet.objects.get(user=user).account_number, "")
        attempt.refresh_from_db()
        self.assertNotEqual(attempt.status, WemaProvisioningAttempt.VERIFIED)

    def test_a_cache_outage_in_account_recovery_does_not_stop_the_credit_sweep(self):
        """An uncaught cache error in the recovery step ended the whole run before
        a single statement was read."""
        from django.core.cache import cache as real_cache

        pending, _ = make_user("08030000884", "recovery-cache@zitch.app", identity_verified=False)
        WemaProvisioningAttempt.objects.create(
            user=pending, tracking_id="otp-recovery-cache",
            identity_type=WemaProvisioningAttempt.NIN,
            identity_hash=hash_identifier("12345678904"), identity_last4="8904",
            expires_at=timezone.now() + timedelta(minutes=10))
        payee, _ = make_user("08030000885", "recovery-cache-payee@zitch.app")
        wallet = Wallet.objects.get(user=payee)
        wallet.account_number = "0155500085"
        wallet.account_reference = wema_account_reference(payee)
        wallet.bank_name = "Wema Bank"
        wallet.save(update_fields=["account_number", "account_reference", "bank_name"])
        deposit = {"referenceId": "CACHE-DOWN-DEPOSIT", "amount": "21000", "creditType": "Credit",
                   "status": "Successfull", "date": timezone.localdate().isoformat() + "T11:52:00"}

        original_add = real_cache.add

        def add(key, *args, **kwargs):
            if str(key).startswith("partner-bank-account-recovery"):
                raise ConnectionError("cache down")
            return original_add(key, *args, **kwargs)

        with patch("utility.management.commands.reconcile_wema.cache.add", side_effect=add), \
             patch("utility.wema.get_account_details",
                   return_value={"success": False, "message": "Account details not found"}), \
             patch("utility.wema.lift_debit_restriction", return_value={"success": True}), \
             patch("utility.wema.get_transactions",
                   return_value={"success": True, "transactions": [deposit]}):
            call_command("reconcile_wema", "--account-recovery-limit=20",
                         stdout=StringIO(), stderr=StringIO())
        self.assertTrue(Transaction.objects.filter(reference="WEMA-CR-CACHE-DOWN-DEPOSIT").exists())

    def test_keeps_recovery_retryable_while_wema_is_still_pending(self):
        user, _ = make_user("08030000883", "still-pending@zitch.app",
                            identity_verified=False)
        attempt = WemaProvisioningAttempt.objects.create(
            user=user, tracking_id="otp-recovery-2",
            identity_type=WemaProvisioningAttempt.NIN,
            identity_hash=hash_identifier("12345678902"), identity_last4="8902",
            expires_at=timezone.now() + timedelta(minutes=10))
        self._run({"success": False, "message": "Account details not found"})
        self.assertEqual(Wallet.objects.get(user=user).account_number, "")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, WemaProvisioningAttempt.PENDING)


class WemaReconcileTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08030000999", "r@zitch.app")
        self.wallet = Wallet.objects.get(user=self.user)
        self.wallet.account_number = "0155500011"
        self.wallet.account_reference = wema_account_reference(self.user)
        self.wallet.bank_name = "Wema Bank"
        self.wallet.save(update_fields=["account_number", "account_reference", "bank_name"])

    def _run(self, txns):
        with patch("utility.wema.get_transactions",
                   return_value={"success": True, "transactions": txns}), \
             patch("utility.wema.lift_debit_restriction",
                   return_value={"success": True}):
            call_command("reconcile_wema")

    def test_retries_pnd_lift_until_the_bank_confirms(self):
        self.wallet.pnd_lifted = False
        self.wallet.save(update_fields=["pnd_lifted"])
        with patch("utility.wema.get_transactions",
                   return_value={"success": True, "transactions": []}), \
             patch("utility.wema.lift_debit_restriction",
                   side_effect=[{"success": False, "message": "temporary"},
                                {"success": True}]) as lift:
            call_command("reconcile_wema")
            self.wallet.refresh_from_db()
            self.assertFalse(self.wallet.pnd_lifted)
            call_command("reconcile_wema")
        self.wallet.refresh_from_db()
        self.assertTrue(self.wallet.pnd_lifted)
        self.assertEqual(lift.call_count, 2)

    def test_credits_inbound_deposit_once(self):
        self._run([_tx("WEMA-DEP-1", 2500)])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("2500.00"))
        # Ledger key is namespaced (WEMA-CR-) so it can't collide with ZTRF/ZPAY/ZFND.
        self.assertTrue(Transaction.objects.filter(reference="WEMA-CR-WEMA-DEP-1",
                                                   direction=Transaction.IN).exists())
        # Re-poll the same window: idempotent on referenceId, no double-credit.
        self._run([_tx("WEMA-DEP-1", 2500)])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("2500.00"))

    def test_reference_namespace_no_collision_with_payout(self):
        # A prior payout burned ledger reference "ZTRF-CLASH". A Wema inbound whose
        # referenceId is the same string must STILL credit (namespaced), not be
        # silently dropped as a duplicate.
        from wallet.services import make_reference  # noqa: F401
        Transaction.objects.create(user=self.user, service="Transfer out", amount=Decimal("10"),
                                   direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
                                   reference="ZTRF-CLASH")
        self._run([_tx("ZTRF-CLASH", 900)])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("900.00"))
        self.assertTrue(Transaction.objects.filter(reference="WEMA-CR-ZTRF-CLASH").exists())

    def test_credits_comma_formatted_amount(self):
        self._run([_tx("WEMA-DEP-C", "12,500.75")])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("12500.75"))

    def test_ignores_debits_and_zero_rows(self):
        self._run([_tx("WEMA-OUT-1", 1000, credit=False), _tx("WEMA-ZERO-1", 0)])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("0.00"))

    def test_apply_wema_credit_skips_non_credit(self):
        self.assertIsNone(apply_wema_credit(self.wallet, _tx("X", 500, credit=False)))
        self.assertIsNone(apply_wema_credit(self.wallet, {"referenceId": "", "amount": 500,
                                                          "creditType": "Credit"}))
        # Unparseable amount on a real credit row -> skipped (logged), not credited.
        self.assertIsNone(apply_wema_credit(self.wallet, {"referenceId": "Y", "amount": "N/A",
                                                          "creditType": "Credit"}))

    def test_only_explicit_success_credit_row_is_funded(self):
        # ALAT TransactionStatus {Default, Successfull, Failed, Pending}. A settled
        # credit funds the wallet; every other/absent value stays uncredited so a
        # deposit never creates spendable money before the bank proves settlement.
        self.assertIsNotNone(apply_wema_credit(self.wallet,
            {"referenceId": "S1", "amount": 700, "creditType": "Credit", "status": "Successfull"}))
        for index, status in enumerate(("Pending", "Failed", "Default", "Unexpected", "", None)):
            row = {"referenceId": f"U{index}", "amount": 700,
                   "creditType": "Credit"}
            if status is not None:
                row["status"] = status
            self.assertIsNone(apply_wema_credit(self.wallet, row), repr(status))
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("700.00"))

    def test_pending_credit_funds_once_it_settles(self):
        # A Pending row is skipped, then the SAME referenceId re-appears settled on a
        # later sweep and funds exactly once — no permanent drop, no double-credit.
        self._run([_tx("WEMA-LATE", 1500, status="Pending")])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("0.00"))
        self._run([_tx("WEMA-LATE", 1500, status="Successfull")])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("1500.00"))
        self._run([_tx("WEMA-LATE", 1500, status="Successfull")])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("1500.00"))

    def test_posted_default_credit_from_bank_history_funds_once(self):
        row = {"referenceId": "BANK-POSTED-1", "tranId": "S42026066",
               "date": timezone.now().isoformat(),
               "rrn": " BANK-POSTED-1", "amount": 500, "balance": "500.00",
               "creditType": "Credit", "status": "Default"}
        self._run([row])
        self._run([row])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("500.00"))
        self.assertEqual(Transaction.objects.filter(reference="WEMA-CR-BANK-POSTED-1").count(), 1)

    def test_reversed_credit_row_not_funded(self):
        # Defense-in-depth beyond the documented enum: the explicit allowlist also
        # keeps a re-spelled non-final status (e.g. Reversed) unsettled.
        self.assertIsNone(apply_wema_credit(self.wallet,
            {"referenceId": "R1", "amount": 900, "creditType": "Credit", "status": "Reversed"}))
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("0.00"))


class WemaReversalGuardTests(TestCase):
    """A bounced payout landing back in the sender's OWN NUBAN as an inbound
    credit must NOT be counted twice (funding sweep + payout reversal): the sweep
    routes it through reverse_transfer (refunds at most once, ever) instead of
    crediting it as funding. docs/wema-migration.md open item 5."""

    PAYOUT_REF = "ZTCHDEADBEEF0001"

    def setUp(self):
        # Wallet already debited ₦1,000 by the payout: ₦5,000 - ₦1,000.
        self.user, _ = make_user("08030000555", "rev@zitch.app", balance="4000")
        self.wallet = Wallet.objects.get(user=self.user)
        self.wallet.account_number = "0155500055"
        self.wallet.account_reference = wema_account_reference(self.user)
        self.wallet.save(update_fields=["account_number", "account_reference"])
        self.payout = Transaction.objects.create(
            user=self.user, service="Transfer to ADA", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference=self.PAYOUT_REF, meta={"reconcile": True, "bank": "GTBank"})

    def _run(self, txns, status="FAILED"):
        with patch("utility.wema.get_transactions",
                   return_value={"success": True, "transactions": txns}), \
             patch("utility.wema.confirm_transfer_status",
                   return_value={"success": True, "status": status}):
            call_command("reconcile_wema", "--payout-older-than-minutes=0")

    def _bounce(self):
        # The reversal row carries our reference in the narration (field-agnostic
        # matching, so referenceId carrying it works too — see test below).
        return _tx("ALAT-REV-77", 1000, narration=f"REV/{self.PAYOUT_REF}/bounced")

    def test_bounced_payout_refunded_exactly_once(self):
        self._run([self._bounce()])
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        # One refund (back to ₦5,000) — NOT the reversal + a funding credit (₦6,000).
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))
        evidence = Transaction.objects.get(reference="WEMA-CR-ALAT-REV-77")
        self.assertEqual(evidence.transaction_status, Transaction.FAILED)
        self.assertEqual((evidence.meta or {})["wema_reversal_evidence"]
                         ["payout_reference"], self.PAYOUT_REF)
        # Re-poll of the same window: the row matches again, but reverse_transfer
        # is a no-op on the already-FAILED payout.
        self._run([self._bounce()])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))

    def test_posted_default_reversal_refunds_without_funding_credit(self):
        row = {**self._bounce(), "status": "Default", "tranId": "S42026067",
               "rrn": " ALAT-REV-77", "balance": "5000.00"}
        self._run([row])
        self._run([row])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))
        self.assertEqual(Transaction.objects.get(
            reference="WEMA-CR-ALAT-REV-77").transaction_status, Transaction.FAILED)

    def test_already_reversed_payout_not_credited_again(self):
        # Phase 2 (payout poller) reversed it in an earlier run…
        from wallet.services import reverse_transfer
        reverse_transfer(self.PAYOUT_REF, only_if_pending=False)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))
        # …then the bounce appears in the polled history: no second credit.
        self._run([self._bounce()])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))
        self.assertEqual(Transaction.objects.get(
            reference="WEMA-CR-ALAT-REV-77").transaction_status, Transaction.FAILED)

    def test_delivered_payout_is_not_undone_by_a_narration_match(self):
        # The customer sends money INTO their own account from another bank and
        # quotes a delivered payout's reference in the narration. That must not
        # turn the delivered payout FAILED (releasing it from the daily caps and
        # the AML scan) or hand the deposit back as a refund: it is held for an
        # operator, who can still confirm a genuine return.
        Transaction.objects.filter(pk=self.payout.pk).update(
            transaction_status=Transaction.SUCCESS, meta={"bank": "GTBank"})
        with patch("utility.alerts.alert") as alerted:
            self.assertIsNone(apply_wema_credit(
                self.wallet, _tx("OWN-TOPUP-1", 1000,
                                 narration=f"{self.PAYOUT_REF}"),
                [self.PAYOUT_REF]))
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.SUCCESS)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4000.00"))
        case = ReversalEvidence.objects.get(payout=self.payout)
        self.assertEqual(case.reason, "narration_reference_on_delivered_payout")
        self.assertTrue(case.is_active)
        alerted.assert_called_once()

    def test_reversal_matched_in_any_field(self):
        # Some rails echo the reference in referenceId rather than narration.
        row = _tx(self.PAYOUT_REF, 1000, narration="TRF REVERSAL")
        self._run([row])
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))
        self.assertEqual(Transaction.objects.get(
            reference=f"WEMA-CR-{self.PAYOUT_REF}").transaction_status,
            Transaction.FAILED)

    def test_unmatched_reversal_marker_is_quarantined(self):
        # Banks do not always echo our payout reference on a returned transfer.
        # With an outbound payout on this wallet, an explicit reversal marker is
        # held for manual reconciliation instead of being credited as funding.
        row = _tx("ALAT-REV-UNKNOWN", 1000,
                  narration="TRANSFER REVERSAL - ORIGINAL REFERENCE UNAVAILABLE")
        self.assertIsNone(apply_wema_credit(self.wallet, row, [self.PAYOUT_REF]))
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4000.00"))
        claim = Transaction.objects.get(reference="WEMA-CR-ALAT-REV-UNKNOWN")
        self.assertEqual(claim.transaction_status, Transaction.FAILED)
        self.assertTrue((claim.meta or {}).get("internal_evidence"))
        self.assertTrue(ReversalEvidence.objects.filter(
            provider_reference="ALAT-REV-UNKNOWN",
            state=ReversalEvidence.ACTIVE,
        ).exists())

    def test_reversal_marker_is_quarantined_even_when_recent_refs_are_empty(self):
        # An empty recent set is not proof this is funding: the originating payout
        # can be old or can use metadata written by a legacy client.  Fail closed
        # on the provider's explicit reversal marker and page for reconciliation.
        user, _ = make_user("08030000558", "marker-only@zitch.app", balance="700")
        wallet = Wallet.objects.get(user=user)
        row = _tx("ALAT-REV-NO-REF", 300,
                  narration="TRANSFER REVERSAL - ORIGINAL REFERENCE UNAVAILABLE")
        with patch("utility.alerts.alert") as alerted:
            self.assertIsNone(apply_wema_credit(wallet, row, self_refs=[]))
        alerted.assert_called_once()
        self.assertIn("unmatched_reversal", alerted.call_args[0][0])
        self.assertEqual(Wallet.objects.get(user=user).balance, Decimal("700.00"))
        self.assertTrue(Transaction.objects.filter(
            reference="WEMA-CR-ALAT-REV-NO-REF",
            transaction_status=Transaction.FAILED,
            meta__internal_evidence=True,
        ).exists())

    def test_unmarked_funding_still_credits_when_recent_refs_are_empty(self):
        # The fail-closed rule is marker-specific.  An ordinary settled inbound
        # row still funds the wallet, including a wallet with no recent payouts.
        user, _ = make_user("08030000559", "ordinary-funding@zitch.app", balance="0")
        wallet = Wallet.objects.get(user=user)
        credited = apply_wema_credit(
            wallet, _tx("WEMA-ORDINARY-DEP", 450, narration="Transfer in"), self_refs=[])
        self.assertIsNotNone(credited)
        self.assertEqual(Wallet.objects.get(user=user).balance, Decimal("450.00"))
        self.assertTrue(Transaction.objects.filter(
            reference="WEMA-CR-WEMA-ORDINARY-DEP").exists())

    def test_reversal_named_field_with_false_value_does_not_quarantine_funding(self):
        user, _ = make_user("08030000560", "false-marker@zitch.app", balance="0")
        wallet = Wallet.objects.get(user=user)
        row = _tx("WEMA-FALSE-MARKER", 225, narration="Transfer in")
        row["reversal"] = False
        row["nested"] = {"isReversal": False}

        credited = apply_wema_credit(wallet, row, self_refs=[])

        self.assertIsNotNone(credited)
        self.assertEqual(Wallet.objects.get(user=user).balance, Decimal("225.00"))

    def test_truthy_boolean_reversal_marker_is_quarantined(self):
        user, _ = make_user("08030000561", "true-marker@zitch.app", balance="0")
        wallet = Wallet.objects.get(user=user)
        row = _tx("WEMA-TRUE-MARKER", 225, narration="Transfer in")
        row["nested"] = {"isReversal": True}

        with patch("utility.alerts.alert") as alerted:
            credited = apply_wema_credit(wallet, row, self_refs=[])

        self.assertIsNone(credited)
        alerted.assert_called_once()
        self.assertEqual(Wallet.objects.get(user=user).balance, Decimal("0.00"))
        self.assertTrue(Transaction.objects.filter(
            reference="WEMA-CR-WEMA-TRUE-MARKER",
            transaction_status=Transaction.FAILED,
            meta__internal_evidence=True,
        ).exists())

    def test_truthy_string_reversal_marker_is_quarantined(self):
        user, _ = make_user("08030000562", "string-marker@zitch.app", balance="0")
        wallet = Wallet.objects.get(user=user)
        row = _tx("WEMA-STRING-MARKER", 225, narration="Transfer in")
        row["is_reversal"] = "yes"

        with patch("utility.alerts.alert"):
            credited = apply_wema_credit(wallet, row, self_refs=[])

        self.assertIsNone(credited)
        self.assertEqual(Wallet.objects.get(user=user).balance, Decimal("0.00"))

    def test_a_quarantined_reversal_pages_rather_than_waiting_for_a_grep(self):
        # A quarantined row credits nothing and self-heals on no later sweep — the
        # only way anyone learns the customer's money is stuck is by reading it off
        # this alert. Silence here is silence on a real customer's money.
        row = _tx("ALAT-REV-UNKNOWN", 1000,
                  narration="TRANSFER REVERSAL - ORIGINAL REFERENCE UNAVAILABLE")
        with patch("utility.alerts.alert") as alerted:
            apply_wema_credit(self.wallet, row, [self.PAYOUT_REF])
        alerted.assert_called_once()
        self.assertIn("unmatched_reversal", alerted.call_args[0][0])
        self.assertEqual(alerted.call_args[1]["reference"], "ALAT-REV-UNKNOWN")

    def test_unmatched_reversal_is_one_durable_case_across_repolls(self):
        row = _tx("ALAT-REV-DURABLE", 375,
                  narration="TRANSFER REVERSAL - ORIGINAL REFERENCE UNAVAILABLE")

        with patch("utility.alerts.alert") as alerted:
            apply_wema_credit(self.wallet, row, self_refs=[])
            apply_wema_credit(self.wallet, row, self_refs=[])

        case = ReversalEvidence.objects.get(provider_reference="ALAT-REV-DURABLE")
        self.assertIsNone(case.payout_id)
        self.assertEqual(case.state, ReversalEvidence.ACTIVE)
        self.assertEqual(case.amount, Decimal("375.00"))
        self.assertEqual(case.observations.get().sightings, 2)
        self.assertEqual(Transaction.objects.filter(
            reference="WEMA-CR-ALAT-REV-DURABLE").count(), 1)
        self.assertEqual(alerted.call_count, 1)

    def test_historical_credit_does_not_hide_an_unmatched_reversal_case(self):
        from wallet.services import settle_reserved_funding

        settle_reserved_funding(
            "WEMA-CR-ALAT-HISTORIC-REV", Decimal("225.00"), self.user)
        before = Wallet.objects.get(user=self.user).balance
        row = _tx("ALAT-HISTORIC-REV", 225,
                  narration="TRANSFER REVERSAL - ORIGINAL REFERENCE UNAVAILABLE")

        with patch("utility.alerts.alert"):
            self.assertIsNone(apply_wema_credit(self.wallet, row, self_refs=[]))

        case = ReversalEvidence.objects.get(provider_reference="ALAT-HISTORIC-REV")
        self.assertEqual(case.reason, "already_credited_unmatched")
        self.assertEqual(case.ledger_transaction.transaction_status,
                         Transaction.SUCCESS)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, before)

    def test_third_party_deposit_still_credits_alongside_payouts(self):
        # A genuine deposit (no payout reference anywhere) credits normally even
        # while the user has an outstanding payout.
        self._run([_tx("WEMA-DEP-9", 2500)], status="IN_PROGRESS")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("6500.00"))
        self.assertTrue(Transaction.objects.filter(reference="WEMA-CR-WEMA-DEP-9").exists())

    def test_other_users_payout_arriving_here_still_credits(self):
        # Recipient-side: an inbound credit carrying ANOTHER user's payout
        # reference is that payout ARRIVING, not a reversal — it must credit.
        other, _ = make_user("08030000556", "other@zitch.app", balance="0")
        Transaction.objects.create(
            user=other, service="Transfer to REV", amount=Decimal("800"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHCAFEBABE0002", meta={"reconcile": True, "bank": "Wema Bank"})
        self._run([_tx("ALAT-IN-88", 800, narration="TRF/ZTCHCAFEBABE0002/from other")],
                  status="IN_PROGRESS")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4800.00"))
        self.assertTrue(Transaction.objects.filter(reference="WEMA-CR-ALAT-IN-88").exists())


@override_settings(PAYOUT_PROVIDER="wema")
class WemaPayoutSettlementTests(TestCase):
    """Wema has no payout webhook, so reconcile_wema must settle/reverse PENDING
    bank payouts by polling confirm_transfer_status."""

    def setUp(self):
        self.user, _ = make_user("08030000777", "p@zitch.app", balance="5000")
        self.wallet = Wallet.objects.get(user=self.user)

    def _pending_payout(self, ref, *, created=None):
        # Mirrors execute_payout's PENDING row: OUT + reconcile + a bank in meta.
        return make_transaction_at(
            self.user, created=created or timezone.now(),
            service="Transfer to ADA", amount=Decimal("1000"),
            direction=Transaction.OUT, status=Transaction.PENDING,
            reference=ref, meta={"reconcile": True, "bank": "Wema Bank"})

    def _run(self, status):
        with patch("utility.wema.confirm_transfer_status",
                   return_value={"success": True, "status": status}):
            call_command("reconcile_wema", "--payout-older-than-minutes=0")

    def test_pending_payout_settles_on_success(self):
        txn = self._pending_payout("ZTRF-PAY-OK")
        self._run("SUCCESS")
        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.SUCCESS)

    def test_pending_payout_reverses_on_failure(self):
        txn = self._pending_payout("ZTRF-PAY-BAD")
        before = Wallet.objects.get(user=self.user).balance
        self._run("FAILED")
        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.FAILED)
        # Failed payout is refunded to the wallet.
        self.assertEqual(Wallet.objects.get(user=self.user).balance, before + Decimal("1000"))

    def test_unknown_status_left_pending(self):
        txn = self._pending_payout("ZTRF-PAY-WAIT")
        self._run("IN_PROGRESS")
        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, Transaction.PENDING)

    def test_a_freshly_stuck_payout_does_not_page(self):
        # Leaving an unrecognised status PENDING is correct in the minutes after a
        # send — the poller will try again. Paging on that would be pure noise.
        self._pending_payout("ZTRF-PAY-NEW")
        with patch("utility.alerts.alert") as alerted:
            self._run("IN_PROGRESS")
        stuck = [c for c in alerted.call_args_list if "still PENDING" in str(c)]
        self.assertFalse(stuck, "a payout minutes old is not stuck yet")

    def test_a_payout_stuck_for_hours_pages(self):
        """The safety net under every settlement path.

        A payout left PENDING is invisible to all three other controls: it is a
        pending DEBIT, so integrity_check counts it as owed, reconcile_balances
        sees the benign direction, and settlement_report reads a surplus. Without
        this the first signal is the customer.
        """
        from django.utils import timezone

        old = timezone.now() - timedelta(hours=6)
        txn = self._pending_payout("ZTRF-PAY-STUCK", created=old)
        self.assertEqual(Transaction.objects.get(pk=txn.pk).created, old)

        with patch("utility.alerts.alert") as alerted:
            self._run("IN_PROGRESS")
        stuck = [c for c in alerted.call_args_list if "still PENDING" in str(c)]
        self.assertTrue(stuck, "a payout stuck for hours must page")
        self.assertIn("ZTRF-PAY-STUCK", str(stuck[0]))


@override_settings(PAYMENT_PROVIDER="wema")
class AdoptExistingWemaAccountTests(TestCase):
    """The bank refuses to create a customer it already holds ("customer records
    already exist"). Retrying asks for the same creation and is refused the same way.

    There used to be a fetch-and-adopt path for exactly this: ask the rail for the
    NUBAN it already holds and attach it. That path was removed on the grounds that
    ALAT's account-details endpoint needs an account number and cannot be searched by
    phone, and recovery now waits on Wema's wallet-details callback.

    OPEN QUESTION, recorded here because these tests are where it shows: the endpoint
    the removed path called is `GetPartnershipAccountDetails`, which does take a
    `phoneNumber` and is documented in wema.get_account_details as "Step 3 — poll
    until accountNumber is populated". Production reconcile logs read
    "accounts recovered 0/1 checked", which is consistent with the lookup returning
    nothing for this tenant rather than with the endpoint not existing. Either way a
    customer in this state now has no in-app and no operator route to a NUBAN, and a
    wallet without one cannot be paid out from. The tests below pin the behaviour as
    it now is; they do not endorse it."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08030000555", "adopt@zitch.app",
                                          identity_verified=False)

    def _create(self, **payload):
        return self.client.post(
            "/api/wallet/wema/create/",
            data=json.dumps({**payload, "access_token": self.token}),
            content_type="application/json")

    def test_an_already_onboarded_customer_is_no_longer_adopted_from_the_rail(self):
        """Recovery by phone lookup was removed; this pins what replaced it.

        This test used to assert the adopt: the rail was asked for the account it
        already held and the customer left with a NUBAN. attach_existing_bank_account
        now returns "pending Wema's wallet-details callback" without calling the rail
        at all, so the customer is routed to support instead.

        The assertion that matters here is `fetch.assert_not_called()` — the rail is
        deliberately not consulted, rather than consulted and disbelieved. Whether
        that trade is right is a product question and is called out in this class's
        docstring; the code's contract is what this test is for.
        """
        refusal = {"success": False, "message": "Customer records already exist"}
        with patch("utility.wema.create_wallet_request", return_value=refusal), \
             patch("utility.wema.get_account_details") as fetch, \
             patch("utility.wema.lift_debit_restriction") as pnd:
            res = self._create(bvn="22222222222")
        self.assertEqual(res.status_code, 409)
        fetch.assert_not_called()
        pnd.assert_not_called()
        self.assertEqual(Wallet.objects.get(user=self.user).account_number, "")

    def test_adopting_does_not_lift_the_kyc_tier(self):
        # No OTP was answered here, so nothing attests the identity. The user gets a
        # funding account; the tier still needs the normal flow.
        refusal = {"success": False, "message": "Customer records already exist"}
        existing = {"success": True, "account_number": "0123456789",
                    "account_name": "ADA EZE", "bank_name": "Wema Bank"}
        with patch("utility.wema.create_wallet_request", return_value=refusal), \
             patch("utility.wema.get_account_details", return_value=existing), \
             patch("utility.wema.lift_debit_restriction", return_value={"success": True}):
            self._create(bvn="22222222222")
        self.user.refresh_from_db()
        self.assertFalse(self.user.bvn_verified)

    def test_other_failures_are_still_reported(self):
        # Only "already exists" means there is something to adopt.
        with patch("utility.wema.create_wallet_request",
                   return_value={"success": False, "message": "Service unavailable"}), \
             patch("utility.wema.get_account_details") as fetch:
            res = self._create(bvn="22222222222")
        self.assertEqual(res.status_code, 502)
        self.assertIn("Service unavailable", res.json()["message"])
        fetch.assert_not_called()

    def test_an_already_onboarded_customer_with_no_readable_account_reports_the_refusal(self):
        with patch("utility.wema.create_wallet_request",
                   return_value={"success": False, "message": "Customer records already exist"}), \
             patch("utility.wema.get_account_details",
                   return_value={"success": False, "message": "not found"}):
            res = self._create(bvn="22222222222")
        self.assertEqual(res.status_code, 409)
        message = res.json()["message"].lower()
        # Route to support, and do not echo the provider's raw refusal.
        self.assertIn("support", message)
        self.assertNotIn("customer records", message)
        # The customer's bank is named as "your bank", not by the provider's
        # internal product names - "Wallet Service" told them nothing they could
        # act on and matched nothing they could see in the app.
        self.assertIn("your bank", message)
        self.assertNotIn("wallet service", message)
        self.assertEqual(Wallet.objects.get(user=self.user).account_number, "")


@override_settings(PAYMENT_PROVIDER="wema")
class AccountCreateAdoptsExistingWemaAccountTests(TestCase):
    """/api/wallet/account/create/ is the endpoint the funding screen calls.

    It used to carry the same fetch-and-adopt recovery as /api/wallet/wema/create/,
    for the reason that without it a customer whose NUBAN exists only at the bank
    sees "couldn't start account creation" on every attempt and can never leave the
    BVN form. That is once again the customer's experience — see the open question on
    AdoptExistingWemaAccountTests."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08030000556", "adopt2@zitch.app",
                                          identity_verified=False)

    def _create(self, **payload):
        return self.client.post(
            "/api/wallet/account/create/",
            data=json.dumps({**payload, "access_token": self.token}),
            content_type="application/json")

    def test_an_already_onboarded_customer_is_no_longer_adopted_from_the_rail(self):
        """As above, for the funding screen's endpoint.

        Worth noting the two endpoints do NOT answer alike for the same situation:
        /api/wallet/wema/create/ returns 409 and this one returns 502. 502 reads as
        "the bank is broken" when the bank in fact answered clearly, so this is
        pinned as observed rather than endorsed.
        """
        with patch("utility.wema.create_wallet_request",
                   return_value={"success": False, "message": "Customer records already exist"}), \
             patch("utility.wema.get_account_details") as fetch:
            res = self._create(bvn="22222222222")
        self.assertEqual(res.status_code, 502)
        fetch.assert_not_called()
        self.assertEqual(Wallet.objects.get(user=self.user).account_number, "")

    def test_other_failures_are_still_reported(self):
        with patch("utility.wema.create_wallet_request",
                   return_value={"success": False, "message": "Service unavailable"}), \
             patch("utility.wema.get_account_details") as fetch:
            res = self._create(bvn="22222222222")
        self.assertEqual(res.status_code, 502)
        fetch.assert_not_called()


@override_settings(PAYMENT_PROVIDER="wema")
class ReconnectBankAccountAdminTests(TestCase):
    """The operator's route for a wallet left with no account number.

    Every payout from such a wallet is refused for having no source to debit, so this
    action existed to attach the NUBAN the rail already held. It no longer reaches the
    rail and only reports that recovery is waiting on Wema's wallet-details callback —
    see the open question on AdoptExistingWemaAccountTests."""

    def setUp(self):
        from django.contrib.admin.sites import AdminSite

        from wallet.admin import WalletAdmin

        self.user, _ = make_user("08030000777", "reconnect@zitch.app")
        self.admin = WalletAdmin(Wallet, AdminSite())
        self.messages = []
        self.admin.message_user = lambda req, msg, level=None: self.messages.append(msg)

    def _run(self):
        wallet = Wallet.objects.get(user=self.user)
        self.admin.reconnect_bank_account(None, Wallet.objects.filter(pk=wallet.pk))
        wallet.refresh_from_db()
        return wallet

    def test_the_operator_action_attaches_the_verified_customers_account(self):
        """The admin action is the operator's way out again for a verified customer.

        2 Dec 2026: four verified customers had accounts at the bank that were never
        attached, and this action reported "waiting for a callback" for each. The
        bank's account-details read by phone does find them (in the 080... spelling),
        so the action reads it and attaches on a holder-name match.
        """
        found = {"success": True, "account_number": "0123456789",
                 "account_name": "ADA EZE", "bank_name": "Wema Bank"}
        with patch("utility.wema.get_account_details", return_value=found) as fetch:
            wallet = self._run()
        self.assertEqual(wallet.account_number, "0123456789")
        fetch.assert_called_once()

    def test_the_operator_action_refuses_an_account_in_another_name(self):
        found = {"success": True, "account_number": "0123456789",
                 "account_name": "BOLA ADE", "bank_name": "Wema Bank"}
        with patch("utility.wema.get_account_details", return_value=found):
            wallet = self._run()
        self.assertEqual(wallet.account_number, "")
        self.assertIn("does not match", " ".join(self.messages).lower())

    def test_an_unverified_customer_is_not_looked_up(self):
        self.user.bvn_verified = self.user.nin_verified = False
        self.user.save(update_fields=["bvn_verified", "nin_verified"])
        with patch("utility.wema.get_account_details") as fetch:
            wallet = self._run()
        fetch.assert_not_called()
        self.assertEqual(wallet.account_number, "")

    def test_never_replaces_an_account_it_already_has(self):
        wallet = Wallet.objects.get(user=self.user)
        wallet.account_number = "0999999999"
        wallet.save(update_fields=["account_number"])
        with patch("utility.wema.get_account_details") as fetch:
            wallet = self._run()
        fetch.assert_not_called()
        self.assertEqual(wallet.account_number, "0999999999")
        self.assertIn("already has an account number", " ".join(self.messages))

    def test_reports_when_the_rail_holds_nothing(self):
        with patch("utility.wema.get_account_details",
                   return_value={"success": False, "message": "no record"}):
            wallet = self._run()
        self.assertEqual(wallet.account_number, "")
        # The operator is told what it is waiting on, not what the rail said —
        # nothing asks the rail any more.
        self.assertIn("no funding account is available", " ".join(self.messages).lower())


@override_settings(PAYOUT_PROVIDER="wema")
class WemaPartialReversalTests(TestCase):
    """A credit quoting a payout reference but NOT its amount is not a reversal.

    reverse_transfer refunds the payout's amount, not the amount that landed, so
    treating a partial return as a clean reversal credits the wrong number and
    drops the real money at the same time.
    """

    PAYOUT_REF = "ZTCHDEADBEEF0002"

    def setUp(self):
        # Wallet already debited N1,000 by the payout: N5,000 - N1,000.
        self.user, self.token = make_user(
            "08030000556", "partial@zitch.app", balance="4000")
        self.wallet = Wallet.objects.get(user=self.user)
        self.wallet.account_number = "0155500056"
        self.wallet.account_reference = wema_account_reference(self.user)
        self.wallet.save(update_fields=["account_number", "account_reference"])
        self.payout = Transaction.objects.create(
            user=self.user, service="Transfer to ADA", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference=self.PAYOUT_REF, meta={"reconcile": True, "bank": "GTBank"})

    def _row(self, amount):
        return _tx("ALAT-REV-PART", amount, narration=f"REFUND {self.PAYOUT_REF}")

    def test_a_partial_return_is_quarantined_not_refunded_in_full(self):
        with patch("utility.alerts.alert") as alerted:
            self.assertIsNone(apply_wema_credit(self.wallet, self._row(500),
                                                [self.PAYOUT_REF]))
        # Neither refunded at the payout's value nor credited as funding.
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4000.00"))
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.PENDING)
        evidence = Transaction.objects.get(reference="WEMA-CR-ALAT-REV-PART")
        self.assertEqual(evidence.transaction_status, Transaction.FAILED)
        quarantine = (self.payout.meta or {}).get("wema_reversal_quarantine") or {}
        self.assertTrue(quarantine.get("active"))
        self.assertEqual(quarantine.get("reason"), "partial_amount")
        # And it pages, because the money is now stuck pending a human.
        self.assertTrue([c for c in alerted.call_args_list
                         if "reversal_quarantined" in str(c)], "a partial return must page")

        # The evidence is retained for operations/idempotency but is not a fake
        # failed credit in the customer's history or detail API.
        history = self.client.post(
            "/api/user-transaction-history/",
            data={"access_token": self.token},
            content_type="application/json",
        ).json()["all_site_transactions"]
        self.assertNotIn("WEMA-CR-ALAT-REV-PART",
                         {row["reference"] for row in history})
        detail = self.client.post(
            "/api/transaction/status/",
            data={"access_token": self.token,
                  "reference": "WEMA-CR-ALAT-REV-PART"},
            content_type="application/json",
        )
        self.assertEqual(detail.status_code, 404)

    def test_migration_backfills_legacy_json_hold_and_bounds_metadata(self):
        marker = {
            "active": True,
            "reason": "partial_amount",
            "evidence": [{
                "reason": "partial_amount",
                "inbound_reference": "ALAT-LEGACY-BACKFILL",
                "ledger_reference": "WEMA-CR-ALAT-LEGACY-BACKFILL",
                "received_amount": "400.00",
                "resolved": False,
            }],
            "inbound_references": [f"legacy-{index}" for index in range(50)],
            "resolution_history": [{"index": index} for index in range(50)],
        }
        self.payout.meta = {**(self.payout.meta or {}),
                            "wema_reversal_quarantine": marker}
        self.payout.save(update_fields=["meta"])
        evidence_row = Transaction.objects.create(
            user=self.user,
            service="Payout reversal evidence",
            amount=Decimal("400.00"),
            direction=Transaction.IN,
            transaction_status=Transaction.FAILED,
            reference="WEMA-CR-ALAT-LEGACY-BACKFILL",
            meta={"internal_evidence": True},
        )

        migration = importlib.import_module(
            "wallet.migrations.0021_reversal_evidence")
        from django.apps import apps

        migration.backfill_reversal_evidence(apps, None)

        case = ReversalEvidence.objects.get(
            provider_reference="ALAT-LEGACY-BACKFILL")
        self.assertEqual(case.payout, self.payout)
        self.assertEqual(case.ledger_transaction, evidence_row)
        self.assertEqual(case.initial_reason, "partial_amount")
        self.assertEqual(case.reason, "partial_amount")
        self.payout.refresh_from_db()
        summary = self.payout.meta["wema_reversal_quarantine"]
        self.assertTrue(summary["active"])
        self.assertNotIn("evidence", summary)
        self.assertNotIn("inbound_references", summary)
        self.assertNotIn("resolution_history", summary)

    def test_migration_keeps_same_reference_associated_with_both_payouts(self):
        second = Transaction.objects.create(
            user=self.user, service="Transfer to BOB", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHDEADBEEF0003", meta={"bank": "GTBank"},
        )
        for payout in (self.payout, second):
            payout.meta = {
                **(payout.meta or {}),
                "wema_reversal_quarantine": {
                    "active": True,
                    "evidence": [{
                        "reason": "partial_amount",
                        "inbound_reference": "ALAT-LEGACY-SHARED",
                        "ledger_reference": "WEMA-CR-ALAT-LEGACY-SHARED",
                        "received_amount": "500.00",
                    }],
                },
            }
            payout.save(update_fields=["meta"])
        Transaction.objects.create(
            user=self.user, service="Payout reversal evidence",
            amount=Decimal("500"), direction=Transaction.IN,
            transaction_status=Transaction.FAILED,
            reference="WEMA-CR-ALAT-LEGACY-SHARED",
            meta={"internal_evidence": True},
        )
        migration = importlib.import_module("wallet.migrations.0021_reversal_evidence")
        from django.apps import apps

        migration.backfill_reversal_evidence(apps, None)

        case = ReversalEvidence.objects.get(
            provider_reference="ALAT-LEGACY-SHARED")
        self.assertEqual(case.state, ReversalEvidence.CONFLICT)
        self.assertEqual(case.reason, "provider_reference_reused")
        self.assertEqual(
            set(case.associated_payouts.values_list("pk", flat=True)),
            {self.payout.pk, second.pk},
        )
        for payout in (self.payout, second):
            payout.refresh_from_db()
            self.assertTrue(payout.meta["wema_reversal_quarantine"]["active"])

    def test_migration_quarantines_a_reused_legacy_ledger_row_without_crashing(self):
        ledger = Transaction.objects.create(
            user=self.user, service="Payout reversal evidence",
            amount=Decimal("400"), direction=Transaction.IN,
            transaction_status=Transaction.FAILED,
            reference="WEMA-CR-LEGACY-SHARED-LEDGER",
            meta={"internal_evidence": True},
        )
        self.payout.meta = {
            **(self.payout.meta or {}),
            "wema_reversal_quarantine": {
                "active": True,
                "evidence": [{
                    "reason": "partial_amount",
                    "inbound_reference": f"ALAT-LEGACY-COLLISION-{index}",
                    "ledger_reference": ledger.reference,
                    "received_amount": "400.00",
                } for index in range(2)],
            },
        }
        self.payout.save(update_fields=["meta"])
        migration = importlib.import_module("wallet.migrations.0021_reversal_evidence")
        from django.apps import apps

        migration.backfill_reversal_evidence(apps, None)

        cases = list(ReversalEvidence.objects.filter(
            provider_reference__startswith="ALAT-LEGACY-COLLISION-"))
        self.assertEqual(len(cases), 2)
        self.assertEqual({case.state for case in cases}, {ReversalEvidence.CONFLICT})
        self.assertEqual({case.reason for case in cases}, {"ledger_reference_reused"})
        self.assertEqual(sum(case.ledger_transaction_id == ledger.pk for case in cases), 1)

    def test_migration_bounds_invalid_money_and_approval_inputs(self):
        self.payout.meta = {
            **(self.payout.meta or {}),
            "wema_reversal_quarantine": {
                "active": True,
                "evidence": [
                    {
                        "reason": "legacy_quarantine",
                        "inbound_reference": "ALAT-LEGACY-TOO-LARGE",
                        "received_amount": "1e100",
                    },
                    {
                        "reason": "legacy_resolved",
                        "inbound_reference": "ALAT-LEGACY-HUGE-APPROVAL",
                        "received_amount": "100.00",
                        "resolved": True,
                        "resolution": {
                            "disposition": "legacy_resolved",
                            "approval_id": str(2 ** 63),
                        },
                    },
                    {
                        "reason": "legacy_resolved",
                        "inbound_reference": "ALAT-LEGACY-BOOL-APPROVAL",
                        "received_amount": "100.00",
                        "resolved": True,
                        "resolution": {
                            "disposition": "legacy_resolved",
                            "approval_id": True,
                        },
                    },
                    {
                        "reason": "legacy_resolved",
                        "inbound_reference": "ALAT-LEGACY-FLOAT-APPROVAL",
                        "received_amount": "100.00",
                        "resolved": True,
                        "resolution": {
                            "disposition": "legacy_resolved",
                            "approval_id": 1.2,
                        },
                    },
                ],
            },
        }
        self.payout.save(update_fields=["meta"])
        migration = importlib.import_module("wallet.migrations.0021_reversal_evidence")
        from django.apps import apps

        migration.backfill_reversal_evidence(apps, None)

        self.assertFalse(ReversalEvidence.objects.filter(
            provider_reference="ALAT-LEGACY-TOO-LARGE").exists())
        for provider_reference in (
                "ALAT-LEGACY-HUGE-APPROVAL",
                "ALAT-LEGACY-BOOL-APPROVAL",
                "ALAT-LEGACY-FLOAT-APPROVAL"):
            with self.subTest(provider_reference=provider_reference):
                resolution = ReversalEvidenceResolution.objects.get(
                    evidence__provider_reference=provider_reference)
                self.assertIsNone(resolution.approval_id)
        self.payout.refresh_from_db()
        summary = self.payout.meta["wema_reversal_quarantine"]
        self.assertTrue(summary["active"])
        self.assertEqual(summary["reason"], "invalid_legacy_evidence")
        self.assertEqual(summary["invalid_evidence_count"], 1)
        self.assertFalse(migration.Migration.operations[-1].reversible)

    def test_repeat_partial_return_preserves_the_original_quarantine_reason(self):
        with patch("utility.alerts.alert") as alerted:
            self.assertIsNone(apply_wema_credit(
                self.wallet, self._row(500), [self.PAYOUT_REF]))
            self.assertIsNone(apply_wema_credit(
                self.wallet, self._row(500), [self.PAYOUT_REF]))

        self.payout.refresh_from_db()
        quarantine = (self.payout.meta or {}).get("wema_reversal_quarantine") or {}
        self.assertEqual(quarantine.get("reason"), "partial_amount")
        self.assertNotIn("orphaned_evidence", quarantine.get("reasons") or [])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4000.00"))
        row_alerts = [c for c in alerted.call_args_list
                      if "reversal_quarantined" in str(c)]
        self.assertEqual(len(row_alerts), 1)

    def test_terminal_status_quarantine_stays_in_the_recurring_review_alert(self):
        self.payout.transaction_status = Transaction.SUCCESS
        self.payout.meta = {
            **(self.payout.meta or {}),
            "wema_reversal_quarantine": {
                "active": True,
                "reason": "already_credited",
            },
        }
        self.payout.save(update_fields=["transaction_status", "meta"])

        with patch("utility.alerts.alert") as alerted, \
             patch("utility.wema.get_transactions", return_value={
                 "success": True, "complete": True, "transactions": []}), \
             patch("utility.management.commands.reconcile_wema.alert_due",
                   return_value=True):
            call_command("reconcile_wema", "--payout-older-than-minutes=0")

        review = [c for c in alerted.call_args_list
                  if "quarantine(s) still require" in str(c)]
        self.assertTrue(review)
        self.assertIn(self.PAYOUT_REF, str(review[0]))

    def test_partial_return_blocks_phase_two_status_refund_in_the_same_run(self):
        with patch("utility.wema.get_transactions", return_value={
                "success": True, "transactions": [self._row(500)]}), \
             patch("utility.wema.confirm_transfer_status", return_value={
                 "success": False, "pending": False, "status": "FAILED"}) as status:
            call_command("reconcile_wema", "--payout-older-than-minutes=0")

        status.assert_not_called()
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.PENDING)
        self.assertTrue(((self.payout.meta or {})
                         .get("wema_reversal_quarantine") or {}).get("active"))
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4000.00"))

    def test_indexed_hold_blocks_settlement_even_if_json_summary_is_missing(self):
        from wallet.services import settle_or_refund

        with patch("utility.alerts.alert"):
            apply_wema_credit(self.wallet, self._row(500), [self.PAYOUT_REF])
        self.payout.refresh_from_db()
        meta = dict(self.payout.meta or {})
        meta.pop("wema_reversal_quarantine", None)
        self.payout.meta = meta
        self.payout.save(update_fields=["meta"])

        result = settle_or_refund(
            self.payout,
            {"success": False, "pending": False, "status": "FAILED"},
        )

        self.assertEqual(result, "quarantined")
        self.assertEqual(Wallet.objects.get(user=self.user).balance,
                         Decimal("4000.00"))

    def test_previously_credited_return_is_held_and_all_transition_paths_refuse_it(self):
        from wallet.services import (reverse_transfer, settle_or_refund,
                                     settle_payout, settle_reserved_funding)

        # Simulate an older deployment having misclassified the returned payout
        # as ordinary funding before reversal correlation was introduced.
        settle_reserved_funding(
            "WEMA-CR-ALAT-REV-PART", Decimal("1000"), self.user)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))

        with patch("utility.alerts.alert"):
            self.assertIsNone(apply_wema_credit(
                self.wallet, self._row(1000), [self.PAYOUT_REF]))

        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.PENDING)
        self.assertTrue(((self.payout.meta or {})
                         .get("wema_reversal_quarantine") or {}).get("active"))
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))
        self.assertIsNone(reverse_transfer(self.PAYOUT_REF, only_if_pending=False))
        self.assertIsNone(settle_payout(self.PAYOUT_REF))
        self.assertEqual(settle_or_refund(
            self.payout, {"success": False, "pending": False, "status": "FAILED"}),
            "quarantined")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))

    def test_an_exact_return_still_reverses(self):
        self.assertIsNone(apply_wema_credit(self.wallet, self._row(1000),
                                            [self.PAYOUT_REF]))
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000.00"))

    def test_distinct_later_return_after_full_reversal_is_quarantined(self):
        self.assertIsNone(apply_wema_credit(
            self.wallet, self._row(1000), [self.PAYOUT_REF]))
        later = _tx("ALAT-REV-LATER", 200,
                    narration=f"REFUND {self.PAYOUT_REF}")

        with patch("utility.alerts.alert") as alerted:
            self.assertIsNone(apply_wema_credit(
                Wallet.objects.get(user=self.user), later, [self.PAYOUT_REF]))

        self.payout.refresh_from_db()
        marker = self.payout.meta["wema_reversal_quarantine"]
        self.assertTrue(marker["active"])
        self.assertEqual(marker["reason"], "payout_already_reversed")
        self.assertEqual(Wallet.objects.get(user=self.user).balance,
                         Decimal("5000.00"))
        self.assertTrue(Transaction.objects.filter(
            reference="WEMA-CR-ALAT-REV-LATER",
            transaction_status=Transaction.FAILED,
        ).exists())
        alerted.assert_called_once()

    def test_same_reference_amount_change_preserves_original_evidence(self):
        with patch("utility.alerts.alert") as alerted:
            self.assertIsNone(apply_wema_credit(
                self.wallet, self._row(500), [self.PAYOUT_REF]))
            self.assertIsNone(apply_wema_credit(
                self.wallet, self._row(600), [self.PAYOUT_REF]))

        self.payout.refresh_from_db()
        marker = self.payout.meta["wema_reversal_quarantine"]
        evidence = ReversalEvidence.objects.get(payout=self.payout)
        self.assertEqual(evidence.amount, Decimal("500.00"))
        self.assertEqual(evidence.initial_reason, "partial_amount")
        self.assertEqual(
            set(evidence.observations.values_list("amount", flat=True)),
            {Decimal("500.00"), Decimal("600.00")},
        )
        self.assertEqual(evidence.state, ReversalEvidence.CONFLICT)
        self.assertEqual(marker["reason"], "evidence_amount_changed")
        self.assertNotIn("evidence", marker)  # unbounded detail lives in indexed rows
        durable = Transaction.objects.get(reference="WEMA-CR-ALAT-REV-PART")
        self.assertEqual(durable.amount, Decimal("500.00"))
        self.assertEqual(len(alerted.call_args_list), 2)

    def test_reused_provider_reference_keeps_both_payouts_resolvable(self):
        from wallet.services import (resolve_reversal_quarantine,
                                     reversal_quarantine_evidence)

        with patch("utility.alerts.alert"):
            apply_wema_credit(self.wallet, self._row(500), [self.PAYOUT_REF])
        second = Transaction.objects.create(
            user=self.user, service="Transfer to BOB", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.PENDING,
            reference="ZTCHDEADBEEF0003", meta={"bank": "GTBank"},
        )
        reused = _tx(
            "ALAT-REV-PART", 500,
            narration=f"REFUND {second.reference}",
        )
        with patch("utility.alerts.alert"):
            apply_wema_credit(self.wallet, reused, [second.reference])

        case = ReversalEvidence.objects.get(provider_reference="ALAT-REV-PART")
        self.assertEqual(case.state, ReversalEvidence.CONFLICT)
        self.assertEqual(case.reason, "provider_reference_reused")
        self.assertEqual(
            set(case.associated_payouts.values_list("pk", flat=True)),
            {self.payout.pk, second.pk},
        )
        snapshot = reversal_quarantine_evidence(second, str(case.pk))
        self.assertEqual(
            set(snapshot["associated_payout_references"]),
            {self.payout.reference, second.reference},
        )
        self.assertEqual(
            reversal_quarantine_evidence(second, str(case.pk)), snapshot,
        )
        second.meta = {"bank": "GTBank"}
        second.save(update_fields=["meta"])
        from wallet.review_state import transaction_review_map
        self.assertEqual(transaction_review_map([second])[second.pk][0], "reversal")
        before = Wallet.objects.get(user=self.user).balance

        result = resolve_reversal_quarantine(
            second.reference,
            disposition="dismiss_duplicate_evidence",
            reason="Confirmed duplicate provider evidence",
            evidence_snapshot=snapshot,
            actor=self.user,
            approval_id=987654,
            confirmed_amount="500.00",
        )

        self.assertEqual(result["movement"], "0")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, before)
        resolution = ReversalEvidenceResolution.objects.get(approval_id=987654)
        self.assertEqual(resolution.payout, second)
        for payout in (self.payout, second):
            payout.refresh_from_db()
            self.assertFalse(payout.meta["wema_reversal_quarantine"]["active"])

    def test_resolution_rejects_invalid_approval_ids_without_db_error(self):
        from wallet.services import (resolve_reversal_quarantine,
                                     reversal_quarantine_evidence)

        with patch("utility.alerts.alert"):
            apply_wema_credit(self.wallet, self._row(500), [self.PAYOUT_REF])
        case = ReversalEvidence.objects.get(payout=self.payout)
        snapshot = reversal_quarantine_evidence(self.payout, str(case.pk))

        for approval_id in (2 ** 63, True, 1.2, "1.2", "-1", ""):
            with self.subTest(approval_id=approval_id):
                with self.assertRaisesMessage(ValueError, "valid approval id"):
                    resolve_reversal_quarantine(
                        self.payout.reference,
                        disposition="confirm_partial_return",
                        reason="Confirmed partial bank return",
                        evidence_snapshot=snapshot,
                        actor=self.user,
                        approval_id=approval_id,
                    )
        case.refresh_from_db()
        self.assertEqual(case.state, ReversalEvidence.ACTIVE)

    def test_many_return_rows_keep_payout_metadata_bounded(self):
        with patch("utility.alerts.alert"):
            for index in range(30):
                row = _tx(
                    f"ALAT-REV-MANY-{index}",
                    100 + index,
                    narration=f"REFUND {self.PAYOUT_REF}",
                )
                self.assertIsNone(apply_wema_credit(
                    Wallet.objects.get(user=self.user), row, [self.PAYOUT_REF]))

        self.payout.refresh_from_db()
        marker = self.payout.meta["wema_reversal_quarantine"]
        self.assertEqual(marker["active_count"], 30)
        self.assertNotIn("evidence", marker)
        self.assertNotIn("resolution_history", marker)
        self.assertLess(len(json.dumps(marker)), 1500)
        self.assertEqual(ReversalEvidence.objects.filter(payout=self.payout).count(), 30)

    def test_provider_success_after_automatic_refund_is_held_not_resettled(self):
        from wallet.services import settle_payout

        self.assertIsNone(apply_wema_credit(
            self.wallet, self._row(1000), [self.PAYOUT_REF]))
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        before = Wallet.objects.get(user=self.user).balance

        outcome = settle_payout(self.payout.reference)

        self.assertIsNone(outcome)
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        self.assertTrue(self.payout.meta["wema_reversal_quarantine"]["active"])
        case = ReversalEvidence.objects.get(payout=self.payout)
        self.assertEqual(case.state, ReversalEvidence.CONFLICT)
        self.assertEqual(case.initial_reason, "exact_return")
        self.assertEqual(case.reason, "provider_success_after_refund")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, before)


class ReversalLookbackTests(TestCase):
    """The reference set the reversal matcher scans is bounded by age.

    Unbounded it grows for the life of the account and is substring-scanned
    against every polled credit row, so a reconcile sweep costs
    payouts-ever x credit-rows — fine today, the slowest thing in the cron later.
    """

    def setUp(self):
        self.user, _ = make_user("08030000557", "lookback@zitch.app", balance="1000")

    def _payout(self, ref, age_days, *, meta=None, amount="100"):
        return make_transaction_at(
            self.user, created=timezone.now() - timedelta(days=age_days),
            service="Transfer to ADA", amount=Decimal(amount),
            direction=Transaction.OUT, status=Transaction.SUCCESS,
            reference=ref, meta={"bank": "GTBank"} if meta is None else meta)

    def test_recent_set_covers_every_bank_payout_metadata_shape(self):
        from wallet.services import self_payout_references

        shapes = (
            {"bank": "GTBank"},
            {"wema_transfer": {"platform_reference": "WEMA-1"}},
            {"account": "0123456789"},
            {"recipient_account": "0123456789"},
            {"recipient_account_number": "0123456789"},
        )
        expected = set()
        for index, meta in enumerate(shapes):
            ref = f"ZTCHMETASHAPE{index}"
            self._payout(ref, 1, meta=meta)
            expected.add(ref)
        # Presence of a legacy key with no value is not bank-payout evidence per
        # is_bank_payout and must not turn an unrelated outbound row into one.
        self._payout("ZTCHMETAEMPTY", 1, meta={"account": ""})

        refs = set(self_payout_references(self.user))
        self.assertTrue(expected.issubset(refs))
        self.assertNotIn("ZTCHMETAEMPTY", refs)

    def test_recent_payouts_are_matched_and_ancient_ones_are_not(self):
        from wallet.services import self_payout_references

        self._payout("ZTCHRECENT01", 3)
        self._payout("ZTCHANCIENT1", 400)
        refs = self_payout_references(self.user)
        self.assertIn("ZTCHRECENT01", refs)
        self.assertNotIn("ZTCHANCIENT1", refs)

    def test_ancient_legacy_payout_is_resolved_from_the_credit_row(self):
        # Keep the normal recent list bounded, but resolve a quoted old reference
        # through the unique reference index.  This row deliberately has no
        # reversal keyword, proving safety does not depend on marker wording.
        from wallet.services import self_payout_references

        payout = self._payout(
            "ZTCHANCIENTACCOUNT", 400, meta={"account": "0123456789"}, amount="100")
        wallet = Wallet.objects.get(user=self.user)
        wallet.balance = Decimal("900")
        wallet.save(update_fields=["balance", "updated"])
        self.assertNotIn(payout.reference, self_payout_references(self.user))

        # The reference sits in a bank-assigned field. Quoted only in the
        # narration of a delivered payout, it is held for review instead
        # (NarrationQuotedReferenceTests).
        row = _tx("ALAT-LATE-RETURN", 100, narration="NIP ADVICE")
        row["originalTransactionReference"] = payout.reference
        self.assertIsNone(apply_wema_credit(wallet, row, self_refs=[]))
        payout.refresh_from_db()
        self.assertEqual(payout.transaction_status, Transaction.FAILED)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("1000.00"))
        self.assertEqual(Transaction.objects.get(
            reference="WEMA-CR-ALAT-LATE-RETURN").transaction_status,
            Transaction.FAILED)

    def test_ancient_generated_reference_is_found_inside_provider_prefix(self):
        # Provider narrations sometimes glue their own label to our reference.
        # The all-time indexed fallback must extract the generated 16-character
        # fragment rather than query for the larger "REV-ZTCH..." token.
        payout = self._payout(
            "ZTCHABCDEF012345", 400, meta={"account": "0123456789"}, amount="100")
        wallet = Wallet.objects.get(user=self.user)
        wallet.balance = Decimal("900")
        wallet.save(update_fields=["balance", "updated"])

        row = _tx("ALAT-LATE-PREFIX", 100, narration="BOUNCED")
        row["originalTransactionReference"] = f"REV-{payout.reference}-BOUNCED"
        self.assertIsNone(apply_wema_credit(wallet, row, self_refs=[]))

        payout.refresh_from_db()
        self.assertEqual(payout.transaction_status, Transaction.FAILED)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("1000.00"))

    @override_settings(WEMA_REVERSAL_LOOKBACK_DAYS=500)
    def test_the_window_is_configurable(self):
        from wallet.services import self_payout_references

        self._payout("ZTCHANCIENT2", 400)
        self.assertIn("ZTCHANCIENT2", self_payout_references(self.user))


class NarrationQuotedReferenceTests(TestCase):
    """Payout references are printed on every receipt. Someone the customer paid
    can send the same amount back by hand and quote the reference in the
    narration. For a payout already delivered, that must not be applied as the
    bank's reversal: it marked the transfer failed and refunded a fee the bank
    kept. It is held for an operator instead."""

    PAYOUT_REF = "ZTCHDEADBEEF0077"

    def setUp(self):
        self.user, _ = make_user("08030000577", "narr@zitch.app", balance="4000")
        self.wallet = Wallet.objects.get(user=self.user)
        self.wallet.account_number = "0155500077"
        self.wallet.account_reference = wema_account_reference(self.user)
        self.wallet.save(update_fields=["account_number", "account_reference"])
        self.payout = Transaction.objects.create(
            user=self.user, service="Transfer to ADA", amount=Decimal("1000"),
            direction=Transaction.OUT, transaction_status=Transaction.SUCCESS,
            reference=self.PAYOUT_REF, meta={"bank": "GTBank"})

    def test_narration_only_match_on_a_delivered_payout_is_held(self):
        row = _tx("ALAT-MANUAL-1", 1000, narration=f"refund {self.PAYOUT_REF}")
        with patch("utility.alerts.alert"):
            self.assertIsNone(apply_wema_credit(self.wallet, row, [self.PAYOUT_REF]))
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.SUCCESS)
        marker = self.payout.meta["wema_reversal_quarantine"]
        self.assertTrue(marker["active"])
        self.assertEqual(marker["reason"], "narration_reference_on_delivered_payout")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("4000"))

    def test_reference_in_a_bank_field_still_reverses_a_delivered_payout(self):
        row = _tx(f"REV-{self.PAYOUT_REF}", 1000, narration="Transfer reversal")
        self.assertIsNone(apply_wema_credit(self.wallet, row, [self.PAYOUT_REF]))
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000"))

    def test_narration_match_on_a_pending_payout_still_reverses(self):
        self.payout.transaction_status = Transaction.PENDING
        self.payout.save(update_fields=["transaction_status"])
        row = _tx("ALAT-REV-88", 1000, narration=f"REV/{self.PAYOUT_REF}/bounced")
        self.assertIsNone(apply_wema_credit(self.wallet, row, [self.PAYOUT_REF]))
        self.payout.refresh_from_db()
        self.assertEqual(self.payout.transaction_status, Transaction.FAILED)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("5000"))

"""The compliance obligations the policy pack already promised a regulator.

Each test names the commitment it enforces, because that is the only thing that makes
these features falsifiable: "we monitor for structuring" is unreviewable, "a case exists
with a 30-day deadline and it goes red when missed" is not.
"""
import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from compliance.models import AmlCase, DataSubjectRequest, Dispute
from compliance.services import (close_case, erase_user_data, export_user_data,
                                 open_case, open_dispute, resolve_dispute,
                                 scan_transactions)
from wallet.models import Transaction, Wallet
from wallet.services import credit, debit
from wallet.tests import make_user


@override_settings(VELOCITY_MAX_OUT_10MIN=0, AML_THRESHOLD_NGN=Decimal("5000000"))
class AmlMonitoringTests(TestCase):
    def setUp(self):
        self.user, self.token = make_user("08088880001", "aml@zitch.app",
                                          balance="20000000", tier=3)
        # These rules are about multi-million-naira movements, which the existing
        # ≥₦100,000 face gate refuses outright — so the subject has to be past it for the
        # monitoring to have anything to see.
        self.user.face_verified = True
        self.user.address_verified = True
        self.user.save(update_fields=["face_verified", "address_verified"])

    def test_a_threshold_breach_opens_a_case_with_a_30_day_deadline(self):
        # The policy: SARs filed with NFIU "within 30 days of detection".
        txn = debit(self.user, Decimal("5000000"), "Transfer to BIG CO")
        counts = scan_transactions()
        self.assertEqual(counts["threshold"], 1)
        case = AmlCase.objects.get()
        self.assertEqual(case.trigger, AmlCase.THRESHOLD)
        self.assertEqual(case.evidence["reference"], txn.reference)
        self.assertEqual((case.due - case.detected).days, AmlCase.SAR_DEADLINE_DAYS)

    def test_below_the_threshold_opens_nothing(self):
        debit(self.user, Decimal("4999999"), "Transfer to BIG CO")
        self.assertEqual(scan_transactions()["threshold"], 0)
        self.assertEqual(AmlCase.objects.count(), 0)

    def test_rescanning_does_not_duplicate_a_case(self):
        # The scanner is a cron with an overlapping window; a real finding must not drown
        # in copies of itself.
        debit(self.user, Decimal("5000000"), "Transfer to BIG CO")
        scan_transactions()
        scan_transactions()
        self.assertEqual(AmlCase.objects.filter(trigger=AmlCase.THRESHOLD).count(), 1)

    def test_structuring_is_caught_across_days(self):
        # Three transfers of ₦3m: each under the ₦5m threshold, together over it, on
        # different days. Spreading them is what evades the ₦5m DAILY cap — which is also
        # why the structuring window has to be multi-day to be reachable at all.
        from wallet.tests import make_transaction_at

        for i in range(3):
            make_transaction_at(
                self.user,
                created=timezone.now() - timedelta(days=i + 1),
                amount="3000000",
                service=f"Transfer to SPLIT {i}",
                status=Transaction.SUCCESS,
            )
        counts = scan_transactions()
        self.assertEqual(counts["structuring"], 1)
        case = AmlCase.objects.get(trigger=AmlCase.STRUCTURING)
        self.assertEqual(case.evidence["rows"], 3)
        self.assertEqual(Decimal(case.evidence["total"]), Decimal("9000000"))

    def test_a_24_hour_structuring_window_would_be_unreachable(self):
        # Pinning the finding, not just the fix: with a one-day window the rule cannot
        # fire, because a Tier-3 customer's whole day is capped at the threshold itself.
        # If someone "tidies" the window back to 24h, this fails and says why.
        from accounts.models import User
        self.assertLessEqual(User.DAILY_TRANSFER_LIMITS[3],
                             Decimal(str(settings.AML_THRESHOLD_NGN)))
        from compliance import services
        self.assertGreater(services.STRUCTURING_WINDOW_HOURS, 24)

    def test_ordinary_small_spending_is_not_structuring(self):
        # Amounts nowhere near the threshold are just spending; flagging them would bury
        # the queue in noise and train people to close cases unread.
        for i in range(20):
            debit(self.user, Decimal("5000"), f"Airtime {i}")
        self.assertEqual(scan_transactions()["structuring"], 0)

    @override_settings(AML_VELOCITY_MIN_ROWS_24H=5)
    def test_a_busy_day_opens_a_velocity_case(self):
        for i in range(6):
            debit(self.user, Decimal("1000"), f"Airtime {i}")
        with mock.patch("compliance.services.VELOCITY_MIN_ROWS", 5):
            self.assertEqual(scan_transactions()["velocity"], 1)

    def test_failed_rows_are_not_monitored(self):
        txn = debit(self.user, Decimal("5000000"), "Transfer to BIG CO")
        txn.transaction_status = Transaction.FAILED
        txn.save(update_fields=["transaction_status"])
        self.assertEqual(scan_transactions()["threshold"], 0)

    def test_internal_reversal_adjustment_is_not_customer_aml_activity(self):
        Transaction.objects.create(
            user=self.user,
            amount=Decimal("5000000"),
            direction=Transaction.OUT,
            transaction_status=Transaction.SUCCESS,
            reference="INTERNAL-REVERSAL-AML",
            service="Duplicate payout-refund correction",
            meta={"internal_movement": True, "reversal_resolution": True},
        )
        counts = scan_transactions()
        self.assertEqual(counts["scanned"], 0)
        self.assertEqual(counts["threshold"], 0)
        self.assertFalse(AmlCase.objects.exists())

    def test_monitoring_does_not_block_the_transaction(self):
        # The policy wording says a suspicious transaction is "blocked pending
        # investigation". The code flags and does not block — deliberately, and
        # documented in docs/compliance-operations.md: auto-blocking at exactly the
        # Tier-3 cap would refuse legitimate top-tier transfers. This test pins the
        # actual behaviour so the divergence cannot be discovered by accident.
        txn = debit(self.user, Decimal("5000000"), "Transfer to BIG CO")
        scan_transactions()
        self.assertEqual(Transaction.objects.get(pk=txn.pk).transaction_status,
                         Transaction.PENDING)
        self.assertTrue(AmlCase.objects.exists())


class AmlCaseClosureTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08088880002", "aml2@zitch.app")
        self.case = open_case(self.user, AmlCase.THRESHOLD, evidence={"amount": "6000000"})

    def test_closing_requires_a_narrative(self):
        # A dismissal with no reason is indistinguishable from an unworked case.
        with self.assertRaises(ValueError):
            close_case(self.case, status=AmlCase.DISMISSED, narrative="  ")

    def test_filing_requires_the_nfiu_reference(self):
        # Otherwise "we filed" is an assertion with nothing behind it.
        with self.assertRaises(ValueError):
            close_case(self.case, status=AmlCase.FILED, narrative="Filed with goAML")

    def test_filing_records_whether_it_was_on_time(self):
        close_case(self.case, status=AmlCase.FILED, narrative="Filed with goAML",
                   nfiu_reference="GOAML-2026-0001")
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, AmlCase.FILED)
        from whatsapp.models import AuditLog
        row = AuditLog.objects.filter(action="aml.case_filed").first()
        self.assertTrue(row.after["filed_on_time"])

    def test_an_open_case_past_its_deadline_is_overdue(self):
        self.case.due = timezone.now() - timedelta(days=1)
        self.case.save(update_fields=["due"])
        self.assertTrue(self.case.overdue)
        close_case(self.case, status=AmlCase.DISMISSED, narrative="Reviewed, legitimate")
        self.assertFalse(self.case.overdue)   # closed cases are not a live breach

    def test_the_scan_command_pages_on_an_overdue_case(self):
        self.case.due = timezone.now() - timedelta(days=1)
        self.case.save(update_fields=["due"])
        out, err = StringIO(), StringIO()
        code = 0
        with mock.patch("utility.alerts.alert") as alert_mock:
            try:
                call_command("aml_scan", "--fail-on-overdue", stdout=out, stderr=err)
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, 1)
        self.assertIn("OVERDUE", err.getvalue())
        self.assertTrue(any("filing deadline" in c[0][0] for c in alert_mock.call_args_list))


class DataSubjectExportTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08088880003", "dsr@zitch.app", balance="5000")
        self.user.first_name = "Ada"
        self.user.last_name = "Okafor"
        self.user.address = "12 Marina, Lagos"
        self.user.bvn_hash = "deadbeef"
        self.user.bvn_last4 = "1234"
        self.user.bvn_verified = True
        self.user.save()

    def test_the_export_covers_every_pii_holding_area(self):
        data = export_user_data(self.user)
        for section in ("account", "wallet", "transactions", "linked_banks", "cards",
                        "savings", "loans", "whatsapp", "whatsapp_messages", "disputes",
                        "known_devices"):
            self.assertIn(section, data)
        self.assertEqual(data["account"]["email"], "dsr@zitch.app")
        self.assertEqual(data["account"]["address"], "12 Marina, Lagos")
        self.assertTrue(data["transactions"])

    def test_the_export_holds_only_messages_from_while_the_number_was_theirs(self):
        """A recycled number carries its previous owner's chat. Only messages
        from when this person linked it are theirs to receive."""
        from whatsapp.models import WaMessageLog, WhatsAppLink

        linked = timezone.now() - timedelta(days=1)
        WhatsAppLink.objects.create(user=self.user, wa_msisdn="2348088880003",
                                    status=WhatsAppLink.ACTIVE, linked_at=linked)
        before = WaMessageLog.objects.create(msisdn="2348088880003", direction=WaMessageLog.IN,
                                             text="previous owner's message")
        WaMessageLog.objects.filter(pk=before.pk).update(created=linked - timedelta(days=30))
        WaMessageLog.objects.create(msisdn="2348088880003", direction=WaMessageLog.IN,
                                    text="balance")

        texts = [m["text"] for m in export_user_data(self.user)["whatsapp_messages"]]
        self.assertEqual(texts, ["balance"])

    def test_the_export_never_contains_a_verification_hash(self):
        # The hash is not reversible but it IS a stable identifier — the same BVN always
        # produces it — so handing it out would let the holder re-identify the subject.
        blob = json.dumps(export_user_data(self.user))
        self.assertNotIn("deadbeef", blob)
        # It says what is held, without handing it over.
        self.assertIn("verification hash", export_user_data(self.user)["notice"])

    def test_the_export_is_json_serialisable(self):
        # Decimals and datetimes are the two things that break this in practice.
        json.dumps(export_user_data(self.user))

    def test_the_command_refuses_an_ambiguous_identifier(self):
        make_user("08088880004", "dsr@zitch.app")   # same email, second account
        with self.assertRaises(CommandError):
            call_command("data_subject_request", "--user", "dsr@zitch.app", "--export",
                         stdout=StringIO())

    def test_the_command_records_the_request(self):
        call_command("data_subject_request", "--user", str(self.user.pk), "--export",
                     "--note", "TICKET-9", stdout=StringIO())
        req = DataSubjectRequest.objects.get()
        self.assertEqual(req.kind, DataSubjectRequest.EXPORT)
        self.assertEqual(req.status, DataSubjectRequest.COMPLETED)
        self.assertEqual(req.note, "TICKET-9")
        self.assertEqual((req.due - req.received).days, DataSubjectRequest.RESPONSE_DAYS)


class DataSubjectErasureTests(TestCase):
    def setUp(self):
        self.user, self.token = make_user("08088880005", "erase@zitch.app", balance="7000")
        self.user.first_name = "Ada"
        self.user.address = "12 Marina, Lagos"
        self.user.bvn_hash = "deadbeef"
        self.user.bvn_last4 = "1234"
        self.user.save()
        # The seed credit stays in the ledger (that is what "retained" is checked
        # against) but the balance is settled: erasure refuses while money is held.
        Wallet.objects.filter(user=self.user).update(balance=Decimal("0"))

    def _assert_untouched(self):
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.email, "erase@zitch.app")
        self.assertEqual(self.user.phone, "08088880005")
        self.assertEqual(self.user.bvn_hash, "deadbeef")
        from accounts.models import AccessToken
        self.assertIsNotNone(AccessToken.resolve(self.token))

    def test_erasure_refuses_while_the_wallet_holds_money(self):
        # Erasing a funded account strands the money: the account is deactivated and the
        # identifiers needed to pay it back out are the ones that get cleared.
        from compliance.services import ErasureBlocked
        Wallet.objects.filter(user=self.user).update(balance=Decimal("7000"))
        with self.assertRaises(ErasureBlocked) as ctx:
            erase_user_data(self.user)
        self.assertIn("NGN wallet balance is 7000", str(ctx.exception))
        self._assert_untouched()

    def test_erasure_lists_every_blocker(self):
        from cards.models import VirtualCard
        from compliance.services import ErasureBlocked
        from loans.models import Loan
        from savings.models import FixedSave
        from wallet.models import CurrencyWallet

        now = timezone.now()
        CurrencyWallet.objects.create(user=self.user, currency="USD", balance=Decimal("5"))
        Transaction.objects.create(user=self.user, service="Transfer", amount=Decimal("10"),
                                   reference="PEND-ERASE-1",
                                   transaction_status=Transaction.PENDING)
        Loan.objects.create(user=self.user, principal=Decimal("1000"),
                            interest=Decimal("50"), reference="LN-ERASE-1",
                            due_date=now + timedelta(days=30))
        FixedSave.objects.create(user=self.user, principal=Decimal("1000"),
                                 interest=Decimal("10"), rate=Decimal("0.12"),
                                 duration_days=30, reference="FS-ERASE-1",
                                 matures_at=now + timedelta(days=30))
        VirtualCard.objects.create(user=self.user, last4="4242", expiry="12/29")
        with self.assertRaises(ErasureBlocked) as ctx:
            erase_user_data(self.user)
        msg = str(ctx.exception)
        for part in ("USD wallet balance is 5", "1 pending transaction", "1 open loan",
                     "1 savings plan", "••4242 is active"):
            self.assertIn(part, msg)
        self.assertEqual(len(ctx.exception.blockers), 5)
        self._assert_untouched()

    def test_settled_obligations_do_not_block(self):
        from cards.models import VirtualCard
        from loans.models import Loan
        from savings.models import FixedSave

        now = timezone.now()
        Loan.objects.create(user=self.user, principal=Decimal("1000"), interest=Decimal("50"),
                            reference="LN-ERASE-2", due_date=now, status=Loan.REPAID)
        FixedSave.objects.create(user=self.user, principal=Decimal("1000"),
                                 interest=Decimal("10"), rate=Decimal("0.12"),
                                 duration_days=30, reference="FS-ERASE-2", matures_at=now,
                                 status=FixedSave.MATURED, paid_out=True)
        VirtualCard.objects.create(user=self.user, last4="4243", expiry="12/29",
                                   status=VirtualCard.FROZEN)
        erase_user_data(self.user)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_the_command_reports_the_blockers_and_records_nothing(self):
        Wallet.objects.filter(user=self.user).update(balance=Decimal("7000"))
        with self.assertRaises(CommandError) as ctx:
            call_command("data_subject_request", "--user", str(self.user.pk), "--erase",
                         "--confirm", stdout=StringIO())
        self.assertIn("NGN wallet balance is 7000", str(ctx.exception))
        self.assertFalse(DataSubjectRequest.objects.exists())
        self._assert_untouched()

    def test_erasure_clears_identifiers_and_keeps_the_ledger(self):
        # The whole tension: NDPR erasure vs a 5+ year retention commitment. Resolved by
        # pseudonymising, not deleting.
        before = Transaction.objects.filter(user=self.user).count()
        self.assertTrue(before)
        outcome = erase_user_data(self.user)
        self.user.refresh_from_db()

        self.assertEqual(self.user.first_name, "")
        self.assertIsNone(self.user.phone)
        self.assertEqual(self.user.email, "")
        self.assertEqual(self.user.address, "")
        self.assertEqual(self.user.bvn_hash, "")
        self.assertEqual(self.user.bvn_last4, "")
        self.assertFalse(self.user.is_active)
        self.assertEqual(self.user.username, outcome["pseudonym"])
        # Retained.
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), before)
        self.assertIn("ledger_transactions", outcome["retained"])

    def test_erasure_reaches_every_copy_of_the_identity_and_says_what_it_did(self):
        """The record said the verification hashes were cleared. They were cleared on
        the user row only: the same hash, the last four digits and the legal name the
        provider returned stayed in the proof and session tables, with the refresh
        token, the push token and the device list."""
        from accounts.models import (IdentityProof, KnownDevice, PremblyFaceSession,
                                     PushDevice, RefreshToken, record_identity_proof)
        from transfers.models import Beneficiary
        from wallet.models import WemaFaceSession, WemaProvisioningAttempt
        from whatsapp.models import ConversationState, WaMessageLog, WhatsAppLink

        later = timezone.now() + timedelta(hours=1)
        bvn_hash = "a" * 64
        record_identity_proof(self.user, IdentityProof.BVN, bvn_hash, prehashed=True,
                              source=IdentityProof.WEMA_FACE, provider_reference="corr-77",
                              verified_name="ADA OKAFOR", last4="1234")
        PremblyFaceSession.objects.create(
            user=self.user, widget_id="w", identity_type="bvn", identity_hash=bvn_hash,
            credential_stamp="s", expires_at=later)
        WemaFaceSession.objects.create(
            user=self.user, state="state-1", identity_type="bvn", identity_hash=bvn_hash,
            correlation_id="corr-77", expires_at=later)
        WemaProvisioningAttempt.objects.create(
            user=self.user, tracking_id="trk-1", identity_type="bvn", identity_hash=bvn_hash,
            identity_last4="1234", expires_at=later)
        refresh = RefreshToken.issue(self.user, device_id="device-1")
        PushDevice.objects.create(user=self.user, token="ExponentPushToken[x]")
        KnownDevice.objects.create(user=self.user, device_id="device-1", last_ip="10.0.0.9")
        Beneficiary.objects.create(user=self.user, name="BOLA A", account_number="0123456789",
                                   bank_name="Wema")
        WhatsAppLink.objects.create(user=self.user, wa_msisdn="2348088880005",
                                    status=WhatsAppLink.ACTIVE)
        ConversationState.objects.create(msisdn="2348088880005")
        WaMessageLog.objects.create(msisdn="2348088880005", direction=WaMessageLog.IN,
                                    text="send 500 to Bola")

        outcome = erase_user_data(self.user)

        for model in (IdentityProof, PremblyFaceSession, PushDevice, KnownDevice,
                      Beneficiary, WhatsAppLink, RefreshToken):
            self.assertFalse(model.objects.filter(user=self.user).exists(), model.__name__)
        self.assertFalse(ConversationState.objects.filter(msisdn="2348088880005").exists())
        self.assertIsNone(RefreshToken.rotate(refresh.key, device_id="device-1")[0])
        # The bank's references stay; the hash that names the person does not.
        face = WemaFaceSession.objects.get(user=self.user)
        attempt = WemaProvisioningAttempt.objects.get(user=self.user)
        self.assertEqual((face.correlation_id, attempt.tracking_id), ("corr-77", "trk-1"))
        self.assertNotIn(bvn_hash, (face.identity_hash, attempt.identity_hash))
        self.assertEqual(attempt.identity_last4, "")

        self.assertIs(outcome["verification_hashes_cleared"], True)
        self.assertEqual(outcome["identity_verifications"], [{
            "type": "bvn", "source": IdentityProof.WEMA_FACE, "provider_reference": "corr-77",
            "verified_on": timezone.now().date().isoformat()}])
        self.assertEqual(outcome["deleted"]["refresh_tokens"], 1)
        self.assertEqual(outcome["deleted"]["identity_proofs"], 1)
        self.assertEqual(outcome["deleted"]["saved_recipients"], 1)
        self.assertEqual(outcome["scrubbed"],
                         {"bank_face_sessions": 1, "bank_account_requests": 1})
        # Kept and said so: nothing in the record claims the number is gone from here.
        self.assertTrue(WaMessageLog.objects.filter(msisdn="2348088880005").exists())
        self.assertIn("retained with the WhatsApp number",
                      outcome["retained"]["whatsapp_message_log"])
        self.assertNotIn(bvn_hash, json.dumps(outcome))
        self.assertNotIn("ADA OKAFOR", json.dumps(outcome))

    def test_erasure_kills_the_session(self):
        # A live token would keep the "erased" account reachable as if nothing happened.
        from accounts.models import AccessToken
        self.assertIsNotNone(AccessToken.resolve(self.token))
        erase_user_data(self.user)
        self.assertIsNone(AccessToken.resolve(self.token))

    def test_two_erasures_do_not_collide_on_the_unique_phone(self):
        other, _ = make_user("08088880006", "erase2@zitch.app")
        erase_user_data(self.user)
        erase_user_data(other)   # phone must go to NULL, not ""
        self.assertEqual(DataSubjectRequest.objects.count(), 0)  # recorded by the caller

    def test_the_command_will_not_erase_without_confirmation(self):
        code = 0
        try:
            call_command("data_subject_request", "--user", str(self.user.pk), "--erase",
                         stdout=StringIO())
        except SystemExit as exc:
            code = exc.code
        self.assertEqual(code, 1)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "erase@zitch.app")

    def test_the_command_erases_with_confirmation_and_records_it(self):
        call_command("data_subject_request", "--user", str(self.user.pk), "--erase",
                     "--confirm", "--note", "NDPR-4", stdout=StringIO())
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        req = DataSubjectRequest.objects.get()
        self.assertEqual(req.kind, DataSubjectRequest.ERASE)
        self.assertIn("cleared_fields", req.outcome)
        # The subject label survives the erasure — after one, it is the only handle left.
        self.assertEqual(req.subject_label, "erase@zitch.app")


class DisputeTests(TestCase):
    def setUp(self):
        self.user, self.token = make_user("08088880007", "disp@zitch.app", balance="50000")
        self.txn = debit(self.user, Decimal("5000"), "Transfer to ADEYEMI")
        self.other, self.other_token = make_user("08088880008", "disp2@zitch.app")

    def _post(self, path, body, token=None):
        return self.client.post(
            f"/api/disputes/{path}", data=json.dumps(body),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token or self.token}")

    def test_a_customer_can_dispute_their_own_transaction(self):
        res = self._post("open/", {"reference": self.txn.reference,
                                   "reason": "not_received",
                                   "detail": "Recipient says nothing arrived"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], Dispute.OPEN)
        dispute = Dispute.objects.get()
        self.assertEqual((dispute.due - dispute.created).days, Dispute.RESPONSE_DAYS)

    def test_a_dispute_moves_no_money(self):
        # A customer-raised form that refunded itself would be a free-money button.
        before = Wallet.objects.get(user=self.user).balance
        self._post("open/", {"reference": self.txn.reference, "reason": "not_received"})
        self.assertEqual(Wallet.objects.get(user=self.user).balance, before)

    def test_a_second_tap_does_not_open_a_second_case(self):
        self._post("open/", {"reference": self.txn.reference, "reason": "not_received"})
        self._post("open/", {"reference": self.txn.reference, "reason": "not_received"})
        self.assertEqual(Dispute.objects.count(), 1)

    def test_another_customers_reference_is_refused(self):
        # And refused the same way a nonexistent one is: otherwise the endpoint confirms
        # whether an arbitrary reference exists, which is a lookup oracle over every
        # customer's transaction ids.
        res = self._post("open/", {"reference": self.txn.reference,
                                   "reason": "not_received"}, token=self.other_token)
        self.assertEqual(res.status_code, 400)
        missing = self._post("open/", {"reference": "ZTCH-NOPE",
                                       "reason": "not_received"}, token=self.other_token)
        self.assertEqual(missing.json()["message"], res.json()["message"])

    def test_an_unknown_reason_is_refused(self):
        res = self._post("open/", {"reference": self.txn.reference, "reason": "vibes"})
        self.assertEqual(res.status_code, 400)

    def test_a_customer_sees_only_their_own_disputes(self):
        self._post("open/", {"reference": self.txn.reference, "reason": "not_received"})
        rows = self._post("", {}, token=self.other_token).json()["rows"]
        self.assertEqual(rows, [])

    def test_a_customer_can_withdraw(self):
        dispute_id = self._post("open/", {"reference": self.txn.reference,
                                          "reason": "duplicate"}).json()["dispute_id"]
        res = self._post("withdraw/", {"dispute_id": dispute_id})
        self.assertEqual(res.json()["status"], Dispute.WITHDRAWN)
        # Withdrawn frees the reference, so a customer who withdrew by mistake can
        # re-raise rather than being locked out by the uniqueness constraint.
        again = self._post("open/", {"reference": self.txn.reference, "reason": "duplicate"})
        self.assertEqual(again.status_code, 200)

    def test_due_date_is_the_lagos_calendar_day(self):
        from datetime import datetime, timezone as dt_timezone

        # 23:30 UTC on 12 Dec is 00:30 on 13 Dec in Lagos, so the 14-day
        # deadline falls on 27 Dec for the customer, not the UTC 26 Dec.
        opened = datetime(2026, 12, 12, 23, 30, tzinfo=dt_timezone.utc)
        with mock.patch.object(Dispute._meta.get_field("created"), "_get_default", lambda: opened):
            body = self._post("open/", {"reference": self.txn.reference,
                                        "reason": "not_received"}).json()
        self.assertEqual(body["due"], "2026-12-27")
        self.assertIn("27 Dec", body["message"])
        rows = self._post("", {}).json()["rows"]
        self.assertEqual(rows[0]["due"], "2026-12-27")

    def test_resolving_requires_a_reason(self):
        dispute = open_dispute(self.user, reference=self.txn.reference,
                               reason="wrong_amount")
        with self.assertRaises(ValueError):
            resolve_dispute(dispute, status=Dispute.DECLINED, resolution="   ")

    def test_resolution_records_whether_it_was_on_time(self):
        dispute = open_dispute(self.user, reference=self.txn.reference, reason="duplicate")
        resolve_dispute(dispute, status=Dispute.UPHELD, resolution="Duplicate confirmed")
        from whatsapp.models import AuditLog
        row = AuditLog.objects.filter(action="dispute.upheld").first()
        self.assertTrue(row.after["on_time"])


class DsrFromAdminTests(TestCase):
    """`manage.py data_subject_request` needs a production shell. A deploy without one
    (Render's free tier has none) could not service an NDPR request AT ALL — not an
    answer a regulator accepts for an obligation with a 30-day statutory clock. These
    are the same operations from the browser, keeping the command's security posture:
    the export never reaches the browser, and erasure needs two people."""

    def setUp(self):
        from django.contrib.admin.sites import AdminSite

        from accounts.admin import UserAdmin
        from accounts.models import User

        self.admin = UserAdmin(User, AdminSite())
        self.messages = []
        self.admin.message_user = lambda req, msg, level=None: self.messages.append((msg, level))
        self.subject = User.objects.create(username="0801000900", phone="0801000900",
                                           email="subject@zitch.test", first_name="Ada",
                                           last_name="Eze")
        self.op_a = User.objects.create(username="op-a", email="a@zitch.test", is_staff=True)
        self.op_b = User.objects.create(username="op-b", email="b@zitch.test", is_staff=True)

    def _req(self, actor):
        return type("R", (), {"user": actor})()

    def _subjects(self):
        from accounts.models import User

        return User.objects.filter(pk=self.subject.pk)

    def _said(self):
        return " ".join(m for m, _ in self.messages)

    def test_generic_user_delete_is_disabled(self):
        self.assertFalse(self.admin.has_delete_permission(self._req(self.op_a), self.subject))

    # --- export ---------------------------------------------------------------
    @override_settings(COMPLIANCE_EXPORT_EMAIL="dpo@zitch.ng")
    def test_export_is_emailed_as_a_file_and_never_returned(self):
        with mock.patch("utility.providers.send_email",
                        return_value={"success": True}) as send:
            self.admin.dsr_export(self._req(self.op_a), self._subjects())
        to, subject, body = send.call_args[0]
        self.assertEqual(to, "dpo@zitch.ng")
        attachments = send.call_args[1]["attachments"]
        self.assertEqual(len(attachments), 1)
        payload = json.loads(attachments[0]["content"])
        self.assertTrue(payload)
        # The RECORD travels as a file. Naming the subject in the body and in the admin
        # message is intended — the DPO has to know whose export arrived, and that is
        # what subject_label is for. What must not travel loose is the data itself.
        self.assertNotIn("transactions", body.split("Sections:")[0])
        for blob in (body, self._said()):
            self.assertNotIn(json.dumps(payload["account"], ensure_ascii=False), blob)
        req = DataSubjectRequest.objects.get(kind=DataSubjectRequest.EXPORT)
        self.assertEqual(req.status, DataSubjectRequest.COMPLETED)
        self.assertEqual(req.requested_by, self.op_a)

    @override_settings(COMPLIANCE_EXPORT_EMAIL="dpo@zitch.ng")
    def test_the_export_email_shows_the_customers_address_as_text(self):
        """A valid address may hold markup inside quotes, and the customer chooses it.
        It put a link of theirs into a Zitch email to the compliance officer."""
        self.subject.email = '"<a/href=https://evil.test>Open</a>"@x.com'
        self.subject.full_clean(exclude=["password"])       # the address is accepted
        self.subject.save(update_fields=["email"])
        with mock.patch("utility.providers.send_email", return_value={"success": True}) as send:
            self.admin.dsr_export(self._req(self.op_a), self._subjects())
        self.assertNotIn("<a/href", send.call_args[1]["html"])
        self.assertIn("&lt;a/href", send.call_args[1]["html"])

    @override_settings(COMPLIANCE_EXPORT_EMAIL="")
    def test_export_refuses_rather_than_falling_back_to_the_browser(self):
        with mock.patch("utility.providers.send_email") as send:
            self.admin.dsr_export(self._req(self.op_a), self._subjects())
        send.assert_not_called()
        self.assertFalse(DataSubjectRequest.objects.exists())
        self.assertIn("COMPLIANCE_EXPORT_EMAIL", self._said())

    @override_settings(COMPLIANCE_EXPORT_EMAIL="dpo@zitch.ng")
    def test_a_failed_delivery_is_not_reported_as_delivered(self):
        with mock.patch("utility.providers.send_email",
                        return_value={"success": False, "message": "smtp down"}):
            self.admin.dsr_export(self._req(self.op_a), self._subjects())
        # The row stays: an examiner asks WHEN the export was run, not whether the mail
        # server was up. But the operator must not think it arrived.
        self.assertTrue(DataSubjectRequest.objects.filter(
            kind=DataSubjectRequest.EXPORT).exists())
        self.assertIn("email failed", self._said())
        self.assertIn("do not treat this as delivered", self._said())

    # --- erasure --------------------------------------------------------------
    def test_erasure_takes_two_people(self):
        self.admin.dsr_request_erasure(self._req(self.op_a), self._subjects())
        req = DataSubjectRequest.objects.get(kind=DataSubjectRequest.ERASE)
        self.assertEqual(req.status, DataSubjectRequest.RECEIVED)

        # The same operator cannot carry out their own request.
        self.admin.dsr_carry_out_erasure(self._req(self.op_a), self._subjects())
        self.subject.refresh_from_db()
        self.assertEqual(self.subject.email, "subject@zitch.test")   # untouched
        self.assertIn("second operator", self._said())

        # A different one can.
        self.admin.dsr_carry_out_erasure(self._req(self.op_b), self._subjects())
        self.subject.refresh_from_db()
        self.assertNotEqual(self.subject.email, "subject@zitch.test")
        req.refresh_from_db()
        self.assertEqual(req.status, DataSubjectRequest.COMPLETED)
        self.assertTrue(req.completed)
        self.assertTrue(req.subject_label)      # the only handle left on the request

    def test_carry_out_refuses_a_funded_account_and_leaves_the_request_open(self):
        from wallet.services import get_or_create_wallet
        wallet = get_or_create_wallet(self.subject)
        wallet.balance = Decimal("250")
        wallet.save(update_fields=["balance"])
        self.admin.dsr_request_erasure(self._req(self.op_a), self._subjects())
        self.admin.dsr_carry_out_erasure(self._req(self.op_b), self._subjects())
        self.subject.refresh_from_db()
        self.assertEqual(self.subject.email, "subject@zitch.test")
        self.assertTrue(self.subject.is_active)
        self.assertIn("NGN wallet balance is 250", self._said())
        req = DataSubjectRequest.objects.get(kind=DataSubjectRequest.ERASE)
        self.assertEqual(req.status, DataSubjectRequest.RECEIVED)
        self.assertEqual(req.outcome, {})

    def test_erasure_refuses_without_a_request(self):
        self.admin.dsr_carry_out_erasure(self._req(self.op_b), self._subjects())
        self.subject.refresh_from_db()
        self.assertEqual(self.subject.email, "subject@zitch.test")
        self.assertIn("no open erasure request", self._said())

    def test_a_second_request_does_not_stack(self):
        self.admin.dsr_request_erasure(self._req(self.op_a), self._subjects())
        self.admin.dsr_request_erasure(self._req(self.op_b), self._subjects())
        self.assertEqual(DataSubjectRequest.objects.filter(
            kind=DataSubjectRequest.ERASE).count(), 1)
        self.assertIn("already open", self._said())

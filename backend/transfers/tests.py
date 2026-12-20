"""Tests for bank transfer (payout) + saved beneficiaries."""
import json
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase, override_settings

from wallet.models import Transaction
from wallet.services import get_or_create_wallet
from wallet.tests import make_user

from .models import Bank, Beneficiary

# What the bank takes on ₦10,000 to another bank: ₦25 NIP charge + 7.5% VAT, and
# ₦50 stamp duty (wallet.transfer_fees), debited with the transfer and refunded with it.
BANK_FEE_10K = Decimal("76.88")


class BankTransferTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test", balance="50000")
        self.bank = Bank.objects.create(code="gtb", name="GTBank", bank_code="058", color="#E32119")
        self._key_seq = 0

    def post(self, path, payload):
        payload = dict(payload)
        if path == "/api/transfers/send/" and "idempotency_key" not in payload:
            self._key_seq += 1
            payload["idempotency_key"] = f"bank-test-{self._key_seq}"
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def test_send_requires_a_client_idempotency_key(self):
        with patch("transfers.views.payout_resolve_account") as resolve:
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789",
                "bank": "gtb", "name": "John Doe", "amount": "1000",
                "transaction_pin": "1234", "idempotency_key": None,
            })
        self.assertEqual(res.status_code, 400)
        self.assertEqual(body.get("code"), "idempotency_key_required")
        resolve.assert_not_called()
        self.assertEqual(self.balance(), Decimal("50000"))

    def balance(self):
        return get_or_create_wallet(self.user).balance

    def test_malformed_account_numbers_are_rejected_before_name_enquiry(self):
        for account in (1234567890, [], {}, "abcdefghij", "٠١٢٣٤٥٦٧٨٩"):
            for path in ("/api/transfers/resolve/", "/api/transfers/send/"):
                with self.subTest(account=account, path=path), patch(
                        "transfers.views.payout_resolve_account") as resolve:
                    res, _body = self.post(path, {
                        "access_token": self.token, "account_number": account,
                        "bank": "gtb", "name": "John Doe", "amount": "1000",
                        "transaction_pin": "1234",
                    })
                    self.assertEqual(res.status_code, 400)
                    resolve.assert_not_called()
        self.assertEqual(self.balance(), Decimal("50000"))

    def test_inactive_bank_cannot_be_used_for_new_enquiry_or_transfer(self):
        self.bank.active = False
        self.bank.save(update_fields=["active"])
        for path in ("/api/transfers/resolve/", "/api/transfers/send/"):
            with self.subTest(path=path), patch("transfers.views.payout_resolve_account") as resolve:
                res, _body = self.post(path, {
                    "access_token": self.token, "account_number": "0123456789",
                    "bank": "gtb", "name": "John Doe", "amount": "1000",
                    "transaction_pin": "1234",
                })
                self.assertEqual(res.status_code, 404)
                resolve.assert_not_called()
        self.assertEqual(self.balance(), Decimal("50000"))

    def test_unavailable_name_enquiry_is_retriable_and_cannot_create_a_payout(self):
        with patch("transfers.views.payout_resolve_account", return_value={
            "success": False, "unreachable": True,
        }), patch("transfers.views.execute_payout") as payout:
            for path in ("/api/transfers/resolve/", "/api/transfers/send/"):
                with self.subTest(path=path):
                    res, body = self.post(path, {
                        "access_token": self.token, "account_number": "0123456789",
                        "bank": "gtb", "name": "John Doe", "amount": "1000",
                        "transaction_pin": "1234",
                    })
                    self.assertEqual(res.status_code, 503)
                    self.assertEqual(body["code"], "name_enquiry_unavailable")
            payout.assert_not_called()
        self.assertEqual(self.balance(), Decimal("50000"))

    def test_transfer_charge_returns_the_nip_fee_with_vat_and_the_stamp_duty(self):
        # The bank takes its schedule charge plus 7.5% VAT (₦25 -> ₦26.88), and
        # ₦50 stamp duty from ₦10,000.
        with patch("utility.providers.payout_charge", return_value=Decimal("25.00")):
            res, body = self.post("/api/transfers/charge/", {"access_token": self.token, "amount": "20000"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["fee"], "76.88")
        self.assertEqual(body["total"], "20076.88")

    def test_transfer_charge_quotes_the_published_tariff_when_the_schedule_is_unavailable(self):
        # The bank charges its fee either way; the quote is never "free" by omission.
        with patch("utility.providers.payout_charge", return_value=None):
            res, body = self.post("/api/transfers/charge/", {"access_token": self.token, "amount": "20000"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["fee"], "76.88")
        self.assertEqual(self.balance(), Decimal("50000"))
        self.assertFalse(Transaction.objects.filter(user=self.user, direction=Transaction.OUT).exists())

    def test_transfer_charge_preserves_confirmed_zero_fee(self):
        # Below ₦10,000, so no stamp duty: the bank's zero NIP fee is the whole quote.
        with patch("utility.providers.payout_charge", return_value=Decimal("0.00")):
            res, body = self.post("/api/transfers/charge/", {"access_token": self.token, "amount": "2000"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertEqual(body["fee"], "0.00")
        with patch("utility.providers.payout_charge", return_value=Decimal("0.00")):
            res, body = self.post("/api/transfers/charge/", {"access_token": self.token, "amount": "20000"})
        self.assertEqual(body["fee"], "50.00")  # the duty alone

    def test_transfer_charge_to_another_wema_account_is_free(self):
        with patch("utility.providers.payout_charge", return_value=Decimal("10.00")):
            res, body = self.post("/api/transfers/charge/", {
                "access_token": self.token, "amount": "2000", "bank": "035"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["fee"], "0.00")

    def test_changed_fee_requires_review_but_does_not_hide_a_completed_transfer(self):
        payload = {
            "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
            "name": "John Doe", "amount": "1000", "transaction_pin": "1234",
            "idempotency_key": "reviewed-total", "expected_total": "1010.75",
        }
        with patch("transfers.views.transfer_fee", return_value=Decimal("12.00")), \
                patch("transfers.views.execute_payout") as payout:
            response, result = self.post("/api/transfers/send/", payload)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(result["code"], "price_changed")
            payout.assert_not_called()
        self.assertEqual(self.balance(), Decimal("50000"))
        with patch("transfers.views.transfer_fee", return_value=Decimal("10.75")):
            response, first = self.post("/api/transfers/send/", payload)
            self.assertEqual(response.status_code, 200, first)
        with patch("transfers.views.transfer_fee") as quote:
            _, replay = self.post("/api/transfers/send/", payload)
            quote.assert_not_called()
            self.assertEqual(first["reference"], replay["reference"])
            self.assertEqual(replay["fee"], "10.75")
        self.assertEqual(self.balance(), Decimal("48989.25"))

    def test_transfer_below_50_rejected(self):
        res, body = self.post("/api/transfers/send/", {
            "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
            "name": "ADEYEMI WILLIAM", "amount": "40", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 400)
        self.assertIn("50", body.get("message", ""))
        self.assertEqual(self.balance(), Decimal("50000"))  # nothing moved

    def test_live_resolution_blocks_name_mismatch(self):
        # With a LIVE name enquiry, an account whose real holder differs from the
        # name the user confirmed must be BLOCKED â€” no debit. (Guards the reported
        # "account mismatch but the transfer went through".)
        with patch("transfers.views.payout_resolve_account",
                   return_value={"success": True, "name": "JANE SMITH"}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 409)
        self.assertEqual(body.get("code"), "account_mismatch")
        self.assertEqual(body.get("resolved_name"), "JANE SMITH")
        self.assertEqual(self.balance(), Decimal("50000"))  # untouched

    def test_live_resolution_allows_matching_name(self):
        # The same holder (tolerant of word order) goes through and debits.
        with patch("transfers.views.payout_resolve_account",
                   return_value={"success": True, "name": "DOE JOHN"}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body.get("success") or body.get("pending"))
        self.assertEqual(self.balance(), Decimal("40000") - BANK_FEE_10K)

    def test_banks_listed(self):
        res, body = self.post("/api/transfers/banks/", {})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body["banks"][0]["code"], "gtb")
        # The picker renders a hosted logo (with a monogram fallback), so the
        # payload must always carry the field â€” blank when unset.
        self.assertIn("logo", body["banks"][0])

    def test_detect_sweeps_only_popular_banks_when_flagged(self):
        # With a `popular` set defined, auto-detect must not fan name-enquiries
        # out to every active bank (each probe is a paid provider call).
        from transfers.services import detect_account_banks
        popular = Bank.objects.create(code="acc", name="Access Bank", bank_code="044",
                                      color="#F68B1F", popular=True)
        probed = []

        def fake_resolve(acct, bank_code):
            probed.append(bank_code)
            return {"success": True, "name": "ADA EZE"}

        # detect_account_banks imports these inside the function, so patch the
        # source module, not transfers.services.
        with patch("utility.providers.payout_live", return_value=True), \
             patch("utility.providers.payout_resolve_account", side_effect=fake_resolve):
            matches = detect_account_banks("0000000001")
        self.assertEqual(probed, [popular.bank_code])  # gtb (not popular) skipped
        self.assertEqual([m["bank"] for m in matches], [popular.code])

    def test_detect_while_the_rail_is_down_says_so_and_keeps_nothing(self):
        # 5 Dec 2026, from 20:37 UTC: every name enquiry came back 502. The empty
        # sweep was cached for ten minutes as "no bank matched", so the customer
        # was told to pick the bank by hand, and kept being told so after the
        # rail came back.
        from django.core.cache import cache

        from transfers.services import detect_account_banks
        self.bank.popular = True
        self.bank.save()
        cache.delete("acctdetect:0000000003")
        down = {"success": False, "unreachable": True, "message": "unavailable"}
        with patch("utility.providers.payout_live", return_value=True), \
             patch("utility.providers.payout_resolve_account", return_value=down):
            matches = detect_account_banks("0000000003")
            self.assertEqual(list(matches), [])
            self.assertTrue(matches.unreachable)
            res, body = self.post("/api/transfers/resolve/", {
                "access_token": self.token, "account_number": "0000000003"})
        self.assertEqual(res.status_code, 503, body)
        self.assertEqual(body.get("code"), "name_enquiry_unavailable")
        self.assertIsNone(cache.get("acctdetect:0000000003"))
        # The rail is back: the very next try finds the bank.
        with patch("utility.providers.payout_live", return_value=True), \
             patch("utility.providers.payout_resolve_account",
                   return_value={"success": True, "name": "ADA EZE"}):
            res, body = self.post("/api/transfers/resolve/", {
                "access_token": self.token, "account_number": "0000000003"})
        self.assertEqual(res.status_code, 200, body)
        self.assertEqual(body["bank"], "gtb")

    def test_detect_still_says_no_match_when_every_bank_answered(self):
        from django.core.cache import cache

        from transfers.services import detect_account_banks
        self.bank.popular = True
        self.bank.save()
        cache.delete("acctdetect:0000000004")
        with patch("utility.providers.payout_live", return_value=True), \
             patch("utility.providers.payout_resolve_account",
                   return_value={"success": False, "message": "Invalid account"}):
            matches = detect_account_banks("0000000004")
            res, body = self.post("/api/transfers/resolve/", {
                "access_token": self.token, "account_number": "0000000004"})
        self.assertFalse(matches.unreachable)
        self.assertEqual(res.status_code, 404, body)

    def test_resolve_requires_10_digits(self):
        res, _ = self.post("/api/transfers/resolve/", {"access_token": self.token, "account_number": "123", "bank": "gtb"})
        self.assertEqual(res.status_code, 400)

    def test_resolve_returns_name(self):
        res, body = self.post("/api/transfers/resolve/", {"access_token": self.token, "account_number": "0123456789", "bank": "gtb"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["name"])
        self.assertEqual(body["bank"], "gtb")  # echoes the bank back

    def test_resolve_auto_detects_bank_without_bank_param(self):
        # No `bank` supplied -> the server detects it (mock: the first active bank)
        # and returns the bank + name so the app can fill it in automatically.
        from django.core.cache import cache
        cache.clear()
        res, body = self.post("/api/transfers/resolve/", {"access_token": self.token, "account_number": "0123456789"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertTrue(body["name"])
        self.assertEqual(body["bank"], "gtb")
        self.assertEqual(len(body["matches"]), 1)

    def test_resolve_flags_mock_when_name_enquiry_not_live(self):
        # Without a live Wema name-enquiry rail the detection is a placeholder, so
        # the response must carry `mock: true` and the app won't auto-fill it as a
        # verified bank/holder (which looked like "mis-detection").
        from django.core.cache import cache
        cache.clear()
        res, body = self.post("/api/transfers/resolve/", {"access_token": self.token, "account_number": "0123456789"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body.get("mock"))
        # An explicit-bank resolve is mock too in this mode.
        res2, body2 = self.post("/api/transfers/resolve/", {"access_token": self.token, "account_number": "0123456789", "bank": "gtb"})
        self.assertTrue(body2.get("mock"))

    def test_send_debits_and_saves_beneficiary(self):
        res, body = self.post("/api/transfers/send/", {
            "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
            "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body["success"])
        self.assertEqual(self.balance(), Decimal("40000") - BANK_FEE_10K)
        # Ledger row settled, beneficiary auto-saved & deduped.
        self.assertEqual(Transaction.objects.get(reference=body["reference"]).transaction_status, Transaction.SUCCESS)
        self.assertEqual(Beneficiary.objects.filter(user=self.user, account_number="0123456789").count(), 1)

    def test_send_to_a_recent_recipient_by_its_stored_bank_code(self):
        # 5 Dec 2026: a recent recipient carries the NIBSS code ("058") the payout
        # stored, and the app sends it straight back as `bank`. That found no bank
        # by slug, so paying a recent failed with "Select a bank".
        self.post("/api/transfers/send/", {
            "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
            "name": "John Doe", "amount": "5000", "transaction_pin": "1234"})
        recent = Beneficiary.objects.get(user=self.user, account_number="0123456789")
        self.assertEqual(recent.bank_code, "058")
        res, body = self.post("/api/transfers/send/", {
            "access_token": self.token, "account_number": "0123456789", "bank": recent.bank_code,
            "name": "John Doe", "amount": "2000", "transaction_pin": "1234"})
        self.assertEqual(res.status_code, 200, body)
        self.assertTrue(body["success"])
        res, body = self.post("/api/transfers/resolve/", {
            "access_token": self.token, "account_number": "0123456789", "bank": "058"})
        self.assertEqual(res.status_code, 200, body)
        self.assertEqual(body["bank"], "gtb")

    def test_an_unknown_bank_is_still_refused(self):
        res, body = self.post("/api/transfers/send/", {
            "access_token": self.token, "account_number": "0123456789", "bank": "999",
            "name": "John Doe", "amount": "2000", "transaction_pin": "1234"})
        self.assertEqual(res.status_code, 404)
        self.assertEqual(body["message"], "Select a bank")

    def test_detect_answers_by_the_deadline_when_a_bank_hangs(self):
        import threading
        import transfers.services as services
        from transfers.services import detect_account_banks
        self.bank.popular = True
        self.bank.save()
        Bank.objects.create(code="acc", name="Access Bank", bank_code="044", color="#F68B1F", popular=True)
        release = threading.Event()

        def fake_resolve(acct, bank_code):
            if bank_code == "044":
                release.wait(5)
                return {"success": False}
            return {"success": True, "name": "ADA EZE"}

        try:
            with patch.object(services, "DETECT_DEADLINE", 0.3), \
                 patch("utility.providers.payout_live", return_value=True), \
                 patch("utility.providers.payout_resolve_account", side_effect=fake_resolve):
                matches = detect_account_banks("0000000002")
        finally:
            release.set()
        self.assertEqual([m["bank"] for m in matches], ["gtb"])

    def test_send_dedupes_beneficiary_on_repeat(self):
        payload = {"access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                   "name": "John Doe", "amount": "5000", "transaction_pin": "1234"}
        self.post("/api/transfers/send/", payload)
        self.post("/api/transfers/send/", payload)
        self.assertEqual(Beneficiary.objects.filter(user=self.user, account_number="0123456789").count(), 1)

    def test_send_rejects_wrong_pin(self):
        res, _ = self.post("/api/transfers/send/", {
            "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
            "name": "John Doe", "amount": "10000", "transaction_pin": "0000",
        })
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.balance(), Decimal("50000"))

    def test_send_rejects_insufficient(self):
        # Fresh user with 30k balance: 40k is within the tier-1 limit (50k) but
        # over balance, so this hits the insufficient-funds path, not the limit.
        poor, token = make_user("08090000009", "poor@zitch.test", balance="30000")
        res, _ = self.post("/api/transfers/send/", {
            "access_token": token, "account_number": "0123456789", "bank": "gtb",
            "name": "John Doe", "amount": "40000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 402)
        self.assertEqual(get_or_create_wallet(poor).balance, Decimal("30000"))

    def test_send_enforces_tier_limit(self):
        # Tier 1 ceiling is 50,000; a 60,000 payout is blocked before any debit.
        res, body = self.post("/api/transfers/send/", {
            "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
            "name": "John Doe", "amount": "60000", "transaction_pin": "1234",
        })
        self.assertEqual(res.status_code, 403)
        self.assertEqual(body["code"], "limit_exceeded")
        self.assertEqual(self.balance(), Decimal("50000"))

    def test_pending_payout_is_not_settled(self):
        # A rail that returns PENDING (queued / awaiting auth) must NOT be settled
        # as Successful â€” the row stays Pending (money debited, flagged for the
        # webhook) and the response says "processing", not "sent".
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "PENDING"}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body.get("pending"))
        self.assertFalse(body.get("success"))
        txn = Transaction.objects.get(reference=body["reference"])
        self.assertEqual(txn.transaction_status, Transaction.PENDING)
        self.assertTrue(txn.meta.get("reconcile"))
        self.assertEqual(self.balance(), Decimal("40000") - BANK_FEE_10K)  # debited, not refunded

    def test_pending_payout_excluded_from_vtu_reconcile_sweep(self):
        """Regression: a PENDING bank payout shares the reconcile+OUT shape with a
        VAS purchase, but must NOT be swept by the partner-bank VAS requery â€” that would
        query the wrong provider for a reference partner-bank VAS never saw (risking a wrong
        refund/settle). It is settled only by the disbursement webhook."""
        from datetime import timedelta

        from django.utils import timezone

        from wallet.services import credit, debit, pending_vas_purchases

        # A PENDING bank payout (what execute_payout leaves on a rail 'PENDING').
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "PENDING"}):
            _, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        payout = Transaction.objects.get(reference=body["reference"])

        # A PENDING VAS purchase (reconcile, no bank meta) for contrast.
        credit(self.user, Decimal("1000"), "Seed")
        vtu = debit(self.user, Decimal("500"), "Airtime",
                    meta={"phone": "08010000001", "reconcile": True})

        cutoff = timezone.now() + timedelta(minutes=1)  # both are "old enough"
        swept = set(pending_vas_purchases(cutoff).values_list("reference", flat=True))
        self.assertIn(vtu.reference, swept)         # VAS purchase is reconciled
        self.assertNotIn(payout.reference, swept)   # bank payout is not

        self.assertEqual(self.balance(), Decimal("40500") - BANK_FEE_10K)  # 50000 - 10000 payout and its fee + 1000 seed - 500 vtu

    def test_send_refunds_when_payout_fails(self):
        """If the payout provider declines, the wallet debit must be reversed."""
        with patch("transfers.services.payout_send",
                   return_value={"success": False, "message": "bank declined"}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 422)
        self.assertEqual(body.get("code"), "transfer_failed")
        self.assertTrue(body.get("refunded"))
        self.assertTrue(body.get("reference"))
        self.assertEqual(self.balance(), Decimal("50000"))  # fully refunded
        self.assertTrue(Transaction.objects.filter(user=self.user, transaction_status=Transaction.FAILED).exists())
        # A failed payout must not save the beneficiary.
        self.assertEqual(Beneficiary.objects.filter(user=self.user).count(), 0)

    def test_bank_limit_refusal_is_concise_and_refunded(self):
        with patch("transfers.services.payout_send", return_value={
                "success": False, "message": "Transfer limit for this account Type exceeded."}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 422)
        self.assertEqual(body["message"], "Limit exceeded.")
        self.assertTrue(body["refunded"])
        self.assertEqual(self.balance(), Decimal("50000"))

    def test_ambiguous_send_timeout_holds_debit_never_refunds(self):
        """CRITICAL: a network timeout on the non-idempotent disburse POST is
        AMBIGUOUS — Wema may already have paid the recipient. The debit MUST be
        HELD (PENDING + reconcile), never refunded. Refunding here drains the float
        (recipient keeps the money, sender made whole) and a retry double-pays. The
        reconcile flag then lets reconcile_wema settle/reverse it on the true
        outcome."""
        with patch("transfers.services.payout_send",
                   return_value={"success": False, "pending": True, "status": "pending",
                                 "message": "Transfer is processing"}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body.get("pending"))
        self.assertFalse(body.get("success"))
        txn = Transaction.objects.get(reference=body["reference"])
        self.assertEqual(txn.transaction_status, Transaction.PENDING)  # held, not settled
        self.assertTrue(txn.meta.get("reconcile"))                     # sweepable
        self.assertEqual(self.balance(), Decimal("40000") - BANK_FEE_10K)             # debited, NOT refunded
        self.assertFalse(
            Transaction.objects.filter(user=self.user, transaction_status=Transaction.FAILED).exists())

    def test_a_refusal_that_lands_while_we_wait_is_not_money_sent(self):
        """12 Dec 2026 audit: the bank answered PROCESSING, then refused it within
        the settlement wait (its callback refunded the row). The answer was
        success=True "Money sent", so the app showed a receipt for money that
        never left. It must be a refusal the app drops its key on."""
        from wallet.services import settle_or_refund

        def bank_refuses_during_wait(txn, budget):
            settle_or_refund(txn, {"success": False, "status": "failed",
                                   "message": "Beneficiary account is dormant"})
            txn.refresh_from_db()

        with patch("transfers.services.payout_send",
                   return_value={"success": False, "pending": True, "status": "pending",
                                 "message": "Transfer is processing"}), \
             patch("transfers.services.await_payout_settlement",
                   side_effect=bank_refuses_during_wait):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 422)
        self.assertFalse(body.get("success"))
        self.assertTrue(body.get("refunded"))
        self.assertNotEqual(body.get("message"), "Money sent")
        txn = Transaction.objects.get(reference=body["reference"])
        self.assertEqual(txn.transaction_status, Transaction.FAILED)
        self.assertEqual(self.balance(), Decimal("50000"))

    def test_accepted_unknown_status_holds_debit_and_reports_pending(self):
        """CRITICAL: a payout Wema ACCEPTED but reported with a status this code
        doesn't recognise must be treated exactly like PENDING — debit held,
        response pending — not as a failure. Misclassifying it refunded an
        in-flight transfer (double-spend) and showed the user "Error / success"."""
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "QUEUED_AT_SWITCH", "reference": "X"}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(body.get("pending"))
        txn = Transaction.objects.get(reference=body["reference"])
        self.assertEqual(txn.transaction_status, Transaction.PENDING)
        self.assertTrue(txn.meta.get("reconcile"))
        self.assertEqual(self.balance(), Decimal("40000") - BANK_FEE_10K)  # held, not refunded

    def test_explicit_failed_status_refunds_even_when_envelope_succeeded(self):
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "DECLINED",
                                 "message": "Transaction declined"}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 422)
        self.assertEqual(body.get("code"), "transfer_failed")
        self.assertTrue(body.get("refunded"))
        self.assertTrue(body.get("reference"))
        self.assertEqual(self.balance(), Decimal("50000"))

    def test_provider_success_echo_is_never_shown_as_the_error(self):
        """A definitive provider rejection whose message is the request-level
        "success" echo must not reach the app as the error text (the
        "Error / success" dialog) — the view substitutes a real sentence."""
        with patch("transfers.services.payout_send",
                   return_value={"success": False, "message": "success"}):
            res, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertEqual(res.status_code, 422)
        self.assertEqual(body.get("code"), "transfer_failed")
        self.assertTrue(body.get("refunded"))
        self.assertTrue(body.get("reference"))
        self.assertNotEqual(body["message"].strip().lower(), "success")
        self.assertEqual(self.balance(), Decimal("50000"))  # definitive -> refunded

    def test_reconcile_flag_committed_before_provider_call(self):
        """A crash between the debit commit and the settle write must leave a row the
        payout sweep (meta__reconcile=True) can still find. Assert the committed
        PENDING row already carries the flag at the moment payout_send is invoked —
        i.e. it is pre-flagged with the debit, not after the call."""
        seen = {}

        def spy(*args, **kwargs):
            row = Transaction.objects.get(reference=args[1])  # args[1] == reference
            seen["reconcile"] = (row.meta or {}).get("reconcile")
            seen["status"] = row.transaction_status
            return {"success": True, "status": "success"}

        with patch("transfers.services.payout_send", side_effect=spy):
            self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        self.assertTrue(seen["reconcile"])                     # flagged BEFORE the send
        self.assertEqual(seen["status"], Transaction.PENDING)

    def test_delivered_payout_clears_reconcile_flag(self):
        """A confirmed-delivered payout is settled AND its reconcile flag cleared, so
        the reconciler never needlessly requeries a completed transfer."""
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}):
            _, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            })
        txn = Transaction.objects.get(reference=body["reference"])
        self.assertEqual(txn.transaction_status, Transaction.SUCCESS)
        self.assertNotIn("reconcile", txn.meta or {})


class DemoSourceAccountTests(TestCase):
    """A NUBAN minted while the payout rail was MOCKED exists nowhere at the bank,
    but stays on the wallet once live keys are set — and it is what we send as the
    payout's sourceAccountNumber. The rail rejects it and blames "the account
    number", which reads as the recipient's."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000009", "demo@zitch.test", balance="50000")
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058", color="#E32119")
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0112345678"
        wallet.bank_name = "Wema Bank (demo)"      # the mock rail's stamp
        wallet.save(update_fields=["account_number", "bank_name"])

    def send(self):
        res = self.client.post("/api/transfers/send/", data=json.dumps({
            "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
            "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            "idempotency_key": "demo-source-send-1",
        }), content_type="application/json")
        return res, res.json()

    @patch("transfers.services.payout_live", create=True, return_value=True)
    @patch("utility.providers.payout_live", return_value=True)
    def test_a_live_payout_is_refused_before_any_debit(self, *_):
        before = get_or_create_wallet(self.user).balance
        with patch("transfers.services.payout_send") as send:
            res, body = self.send()
        self.assertFalse(body.get("success"))
        send.assert_not_called()                                   # never reached the rail
        self.assertEqual(get_or_create_wallet(self.user).balance, before)
        # No outbound row at all — not even a debit-then-refund pair, which is what
        # the user would otherwise watch happen on every attempt.
        self.assertEqual(
            Transaction.objects.filter(user=self.user, direction=Transaction.OUT).count(), 0)
        self.assertIn("test mode", body["message"])

    @patch("utility.providers.payout_live", return_value=False)
    def test_mock_mode_still_works_for_local_and_test_use(self, _live):
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}):
            _, body = self.send()
        self.assertTrue(body.get("success"))


class ClearDemoAccountAdminTests(TestCase):
    """provision_wema_account refuses to replace an existing NUBAN, so a wallet
    stamped with a test-mode one can never be issued a real one without this."""

    def setUp(self):
        from django.contrib.admin.sites import AdminSite

        from wallet.admin import WalletAdmin
        from wallet.models import Wallet

        self.admin = WalletAdmin(Wallet, AdminSite())
        self.messages = []
        self.admin.message_user = lambda req, msg, level=None: self.messages.append(msg)

    def _wallet(self, phone, bank_name):
        user, _ = make_user(phone, f"{phone}@zitch.test", balance="100")
        wallet = get_or_create_wallet(user)
        wallet.account_number = f"01{phone[-8:]}"
        wallet.bank_name = bank_name
        wallet.account_reference = f"ref-{phone}"
        wallet.save(update_fields=["account_number", "bank_name", "account_reference"])
        return wallet

    def test_clears_a_demo_account_but_keeps_the_balance(self):
        from wallet.models import Wallet

        wallet = self._wallet("08010000021", "Wema Bank (demo)")
        self.admin.clear_demo_account(None, Wallet.objects.filter(pk=wallet.pk))
        wallet.refresh_from_db()
        self.assertEqual(wallet.account_number, "")
        self.assertEqual(wallet.account_reference, "")
        self.assertEqual(wallet.balance, Decimal("100.00"))

    def test_never_clears_a_real_account(self):
        from wallet.models import Wallet

        wallet = self._wallet("08010000022", "Wema Bank")
        self.admin.clear_demo_account(None, Wallet.objects.filter(pk=wallet.pk))
        wallet.refresh_from_db()
        self.assertEqual(wallet.account_number, "0110000022")
        self.assertIn("issued by the real bank", " ".join(self.messages))


class PayoutFailureIsRecordedTests(TestCase):
    """A rejected payout used to leave nothing behind but a Failed row: the rail's
    reason went to the user and the log and was then lost. On a deploy with no
    shell and no log access, every failed transfer looked identical."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000031", "why@zitch.test", balance="50000")
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058", color="#E32119")

    def test_the_rails_reason_is_kept_on_the_ledger_row(self):
        reason = "Debit account is restricted"
        with patch("transfers.services.payout_send",
                   return_value={"success": False, "status": "FAILED", "message": reason}):
            res = self.client.post("/api/transfers/send/", data=json.dumps({
                "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
                "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
                "idempotency_key": "failure-reason-send-1",
            }), content_type="application/json")
        self.assertFalse(res.json().get("success"))
        txn = (Transaction.objects.filter(user=self.user, direction=Transaction.OUT)
               .exclude(meta__has_key="transfer_fee_for").first())
        self.assertEqual(txn.transaction_status, Transaction.FAILED)
        self.assertEqual(txn.meta.get("failure"), reason)
        self.assertEqual(txn.meta.get("failure_status"), "FAILED")
        # …and the money came back.
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("50000.00"))

    def test_the_admin_column_reads_it_back(self):
        from django.contrib.admin.sites import AdminSite

        from wallet.admin import TransactionAdmin
        from wallet.models import Transaction as Txn

        row = Txn(meta={"failure": "Debit account is restricted"})
        self.assertEqual(TransactionAdmin(Txn, AdminSite()).failure_reason(row),
                         "Debit account is restricted")
        self.assertEqual(TransactionAdmin(Txn, AdminSite()).failure_reason(Txn(meta={})), "—")


class NoSourceAccountTests(TestCase):
    """With no NUBAN of their own and no shared pool, there is no account to debit.
    payout_send does refuse — but only after the debit, and with "Payouts are
    temporarily unavailable, please try again shortly", which reads as a passing
    outage and invites the one thing that cannot work: waiting."""

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000041", "nosrc@zitch.test", balance="50000")
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058", color="#E32119")
        # Wallet exists (make_user credits it) but was never provisioned a NUBAN.

    def send(self):
        res = self.client.post("/api/transfers/send/", data=json.dumps({
            "access_token": self.token, "account_number": "0123456789", "bank": "gtb",
            "name": "John Doe", "amount": "10000", "transaction_pin": "1234",
            "idempotency_key": "no-source-send-1",
        }), content_type="application/json")
        return res, res.json()

    @override_settings(WEMA={"SOURCE_ACCOUNT": "", "KEYS": {}, "CHANNEL_ID": ""})
    @patch("utility.providers.payout_live", return_value=True)
    def test_says_the_account_is_not_set_up_and_never_debits(self, _live):
        before = get_or_create_wallet(self.user).balance
        with patch("transfers.services.payout_send") as send:
            _, body = self.send()
        self.assertFalse(body.get("success"))
        self.assertIn("isn't set up yet", body["message"])
        send.assert_not_called()
        self.assertEqual(get_or_create_wallet(self.user).balance, before)
        self.assertEqual(
            Transaction.objects.filter(user=self.user, direction=Transaction.OUT).count(), 0)

    @override_settings(WEMA={"SOURCE_ACCOUNT": "0100000001", "KEYS": {}, "CHANNEL_ID": ""})
    @patch("utility.providers.payout_live", return_value=True)
    def test_a_configured_pool_never_funds_a_sender_without_an_account(self, _live):
        # Partnership debits the customer's own account only. A pool left in the
        # environment must not pay out of Zitch's corporate account for them.
        before = get_or_create_wallet(self.user).balance
        with patch("transfers.services.payout_send") as send:
            _, body = self.send()
        self.assertFalse(body.get("success"))
        self.assertIn("isn't set up yet", body["message"])
        send.assert_not_called()
        self.assertEqual(get_or_create_wallet(self.user).balance, before)


class PayoutSourceActivationTests(TestCase):
    def setUp(self):
        self.user, _ = make_user("08010000042", "activate@zitch.test", balance="50000")
        self.bank = Bank.objects.create(code="gtb-activate", name="GTBank", bank_code="058")
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "0452491368"
        wallet.bank_name = "Wema Bank"
        wallet.pnd_lifted = False
        wallet.save(update_fields=["account_number", "bank_name", "pnd_lifted"])

    @patch("utility.providers.payout_live", return_value=True)
    @patch("transfers.services.wema_provider.wema_live", return_value=True)
    @patch("transfers.services.wema_provider.lift_debit_restriction",
           return_value={"success": False, "message": "Resource not found"})
    def test_restricted_source_never_debits_or_calls_transfer(
            self, _lift, _wema_live, _payout_live):
        from .services import PayoutError, execute_payout

        before = get_or_create_wallet(self.user).balance
        with patch("transfers.services.payout_send") as send:
            with self.assertRaises(PayoutError) as caught:
                execute_payout(self.user, Decimal("1000"), "0123456789",
                               self.bank, "JOHN DOE", channel="app")
        self.assertEqual(caught.exception.kind, "source_restricted")
        send.assert_not_called()
        self.assertEqual(get_or_create_wallet(self.user).balance, before)
        self.assertFalse(Transaction.objects.filter(
            user=self.user, direction=Transaction.OUT).exists())

    def _ready_history(self):
        from wallet.models import BankHistoryCheckpoint

        BankHistoryCheckpoint.objects.create(
            wallet=get_or_create_wallet(self.user), account_number="0452491368",
            opening_review_required=False)

    @staticmethod
    def _lift_answers(product, path, body, params=None):
        # What the live gateway answered for an unrestricted account on 2026-11-13.
        from unittest.mock import Mock
        if product == "wallet_bvn":
            res = Mock(status_code=400)
            res.json.return_value = {
                "message": "Request to lift pnd on this account is not permitted.",
                "status": False, "code": "0", "statusCode": "BadRequest"}
        else:
            res = Mock(status_code=404)
            res.json.return_value = {"statusCode": 404, "message": "Resource not found"}
        return res

    UNRESTRICTED = {"success": True, "account_status": "ACTIVE",
                    "restriction_status": " ", "restriction_reported": True}

    @patch("utility.providers.payout_live", return_value=True)
    @patch("transfers.services.wema_provider.wema_live", return_value=True)
    def test_unrestricted_account_status_lets_the_payout_through(self, _wema_live, _payout_live):
        from django.core.cache import cache
        from .services import execute_payout

        cache.clear()
        self._ready_history()
        with patch("utility.wema._post", side_effect=self._lift_answers), \
                patch("utility.wema.get_kyc_status", return_value=self.UNRESTRICTED), \
                patch("transfers.services.payout_send",
                      return_value={"success": True, "status": "success"}) as send:
            execute_payout(self.user, Decimal("1000"), "0123456789",
                           self.bank, "JOHN DOE", channel="app")
        send.assert_called_once()
        self.assertTrue(get_or_create_wallet(self.user).pnd_lifted)

    @patch("utility.providers.payout_live", return_value=True)
    @patch("transfers.services.wema_provider.wema_live", return_value=True)
    def test_a_bank_hold_refusal_refunds_and_stops_further_debits(self, _wema_live, _payout_live):
        from django.core.cache import cache
        from wallet.models import Wallet
        from .services import PayoutError, execute_payout

        cache.clear()
        self._ready_history()
        Wallet.objects.filter(user=self.user).update(pnd_lifted=True)
        before = get_or_create_wallet(self.user).balance
        refused = {"success": False, "message": "Account has Post No Debit restriction"}
        with patch("transfers.services.payout_send", return_value=refused), \
                patch("utility.alerts.alert") as page:
            with self.assertRaises(PayoutError) as caught:
                execute_payout(self.user, Decimal("1000"), "0123456789",
                               self.bank, "JOHN DOE", channel="app")
        self.assertEqual(caught.exception.kind, "provider")
        self.assertEqual(get_or_create_wallet(self.user).balance, before)
        self.assertFalse(get_or_create_wallet(self.user).pnd_lifted)
        self.assertTrue(any("hold" in str(c.args[0]) for c in page.call_args_list))

        # The status read still says "unrestricted", but the bank's refusal wins:
        # the retry is stopped before any debit instead of debiting and refunding.
        rows = Transaction.objects.filter(user=self.user, direction=Transaction.OUT).count()
        with patch("utility.wema._post", side_effect=self._lift_answers), \
                patch("utility.wema.get_kyc_status", return_value=self.UNRESTRICTED) as status, \
                patch("transfers.services.payout_send") as send:
            with self.assertRaises(PayoutError) as again:
                execute_payout(self.user, Decimal("1000"), "0123456789",
                               self.bank, "JOHN DOE", channel="app")
        self.assertEqual(again.exception.kind, "source_restricted")
        send.assert_not_called()
        status.assert_not_called()
        self.assertEqual(
            Transaction.objects.filter(user=self.user, direction=Transaction.OUT).count(), rows)

    @patch("utility.providers.payout_live", return_value=True)
    @patch("transfers.services.wema_provider.wema_live", return_value=True)
    def test_a_recipient_side_refusal_does_not_block_the_sender(self, _wema_live, _payout_live):
        from django.core.cache import cache
        from wallet.models import Wallet
        from .services import PayoutError, execute_payout

        cache.clear()
        self._ready_history()
        Wallet.objects.filter(user=self.user).update(pnd_lifted=True)
        refused = {"success": False, "message": "Beneficiary account is restricted"}
        with patch("transfers.services.payout_send", return_value=refused):
            with self.assertRaises(PayoutError):
                execute_payout(self.user, Decimal("1000"), "0123456789",
                               self.bank, "JOHN DOE", channel="app")
        self.assertTrue(get_or_create_wallet(self.user).pnd_lifted)

    @patch("utility.providers.payout_live", return_value=True)
    @patch("transfers.services.wema_provider.wema_live", return_value=True)
    def test_send_uses_fresh_account_after_cached_wallet_was_replaced(
            self, _wema_live, _payout_live):
        from wallet.models import Wallet
        from .services import execute_payout

        # make_user touched the reverse relation before the NUBAN was attached.
        self.assertEqual(self.user.wallet.account_number, "")
        Wallet.objects.filter(user=self.user).update(
            account_number="0452491369", pnd_lifted=True)
        from wallet.models import BankHistoryCheckpoint

        BankHistoryCheckpoint.objects.create(
            wallet=get_or_create_wallet(self.user), account_number="0452491369",
            opening_review_required=False)
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}) as send:
            execute_payout(self.user, Decimal("1000"), "0123456789",
                           self.bank, "JOHN DOE", channel="app")
        self.assertEqual(send.call_args.kwargs["source_account"], "0452491369")


class SavedBeneficiaryTests(TestCase):
    """Keeping a recipient, naming them, and removing them.

    The distinction under test throughout: every payout records a RECENT, and
    only the customer turns a recent into a saved beneficiary. The two are kept
    apart because the send screen treats a row as proof that money once reached
    that account, and paying by name is only offered against names a customer
    chose for themselves.
    """

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test", balance="50000")
        self.other, self.other_token = make_user("08010000002", "bola@zitch.test")
        self.row = Beneficiary.objects.create(
            user=self.user, name="JOHN DOE", account_number="0123456789",
            bank_name="GTBank", bank_code="058")

    def post(self, path, payload):
        res = self.client.post(path, data=json.dumps(payload), content_type="application/json")
        return res, res.json()

    def test_a_payout_records_a_recent_not_a_saved_beneficiary(self):
        bank = Bank.objects.create(code="gtb2", name="Zenith", bank_code="057")
        from .services import execute_payout
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}):
            execute_payout(self.user, Decimal("1000"), "0999999999", bank,
                           "MUSA ADAMU", channel="app")
        row = Beneficiary.objects.get(user=self.user, account_number="0999999999")
        self.assertFalse(row.saved)
        self.assertEqual(row.nickname, "")

    def test_recent_transfers_list_newest_payment_first(self):
        # The send screen's "Recent transfers" tab reads this order.
        from datetime import timedelta
        from django.utils import timezone
        bank = Bank.objects.create(code="gtb3", name="Kuda Bank", bank_code="50211")
        from .services import execute_payout
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}):
            execute_payout(self.user, Decimal("1000"), "0888888888", bank, "CHIDI EZE", channel="app")
        newest = Beneficiary.objects.get(user=self.user, account_number="0888888888")
        self.assertIsNotNone(newest.last_sent_at)
        older = Beneficiary.objects.create(
            user=self.user, name="ADA OKAFOR", account_number="0011223344", bank_name="Access Bank",
            last_sent_at=timezone.now() - timedelta(days=3))
        _, body = self.post("/api/transfers/beneficiaries/", {"access_token": self.token})
        order = [b["account_number"] for b in body["beneficiaries"]]
        # paid most recently, then paid earlier, then rows from before the date was kept
        self.assertEqual(order, ["0888888888", older.account_number, self.row.account_number])
        self.assertIsNone(body["beneficiaries"][2]["last_sent_at"])
        self.assertTrue(body["beneficiaries"][0]["last_sent_at"])

    def test_saving_keeps_the_recipient(self):
        res, body = self.post("/api/transfers/beneficiaries/save/", {
            "access_token": self.token, "beneficiary_id": self.row.id})
        self.assertEqual(res.status_code, 200)
        self.row.refresh_from_db()
        self.assertTrue(self.row.saved)
        self.assertTrue(body["beneficiary"]["saved"])

    def test_saving_with_a_nickname_sets_the_display_name(self):
        _, body = self.post("/api/transfers/beneficiaries/save/", {
            "access_token": self.token, "beneficiary_id": self.row.id, "nickname": "Mum"})
        self.row.refresh_from_db()
        self.assertEqual(self.row.nickname, "Mum")
        self.assertEqual(body["beneficiary"]["display_name"], "Mum")
        # The holder name is untouched: bank_transfer re-confirms against it.
        self.assertEqual(self.row.name, "JOHN DOE")

    def test_naming_a_recent_also_keeps_it(self):
        # Otherwise a customer names someone "Mum" in the app and then cannot pay
        # "Mum" in the chat, because paying by name only reads saved rows.
        self.post("/api/transfers/beneficiaries/rename/", {
            "access_token": self.token, "beneficiary_id": self.row.id, "nickname": "Mum"})
        self.row.refresh_from_db()
        self.assertTrue(self.row.saved)

    def test_a_duplicate_nickname_is_refused(self):
        second = Beneficiary.objects.create(
            user=self.user, name="MUSA ADAMU", account_number="0999999999",
            bank_name="Zenith", saved=True, nickname="Mum")
        res, body = self.post("/api/transfers/beneficiaries/rename/", {
            "access_token": self.token, "beneficiary_id": self.row.id, "nickname": "mum"})
        self.assertEqual(res.status_code, 409)
        self.row.refresh_from_db()
        self.assertEqual(self.row.nickname, "")
        self.assertEqual(second.nickname, "Mum")

    def test_a_nickname_of_digits_is_refused(self):
        # In a chat message a numeric nickname is indistinguishable from an
        # account number, and both arrive as bare text.
        res, _ = self.post("/api/transfers/beneficiaries/rename/", {
            "access_token": self.token, "beneficiary_id": self.row.id, "nickname": "0123456789"})
        self.assertEqual(res.status_code, 400)

    def test_clearing_the_nickname_leaves_the_recipient_saved(self):
        self.row.saved, self.row.nickname = True, "Mum"
        self.row.save()
        _, body = self.post("/api/transfers/beneficiaries/rename/", {
            "access_token": self.token, "beneficiary_id": self.row.id, "nickname": ""})
        self.row.refresh_from_db()
        self.assertEqual(self.row.nickname, "")
        self.assertTrue(self.row.saved)
        self.assertEqual(body["beneficiary"]["display_name"], "JOHN DOE")

    def test_deleting_removes_the_row_entirely(self):
        # Not merely unsaved: a row left behind still answers the send screen's
        # typed-account fast path, which is not what "remove" means.
        res, _ = self.post("/api/transfers/beneficiaries/delete/", {
            "access_token": self.token, "beneficiary_id": self.row.id})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Beneficiary.objects.filter(pk=self.row.pk).exists())

    def test_another_customers_recipient_is_untouchable(self):
        for path in ("save", "rename", "delete"):
            res, _ = self.post(f"/api/transfers/beneficiaries/{path}/", {
                "access_token": self.other_token, "beneficiary_id": self.row.id,
                "nickname": "Mine"})
            self.assertEqual(res.status_code, 404, path)
        self.row.refresh_from_db()
        self.assertFalse(self.row.saved)
        self.assertEqual(self.row.nickname, "")

    def test_the_list_still_carries_what_shipped_apps_read(self):
        # A phone that has not updated must keep rendering exactly what it does
        # today, so `name` and `initials` stay off the holder name.
        self.row.nickname, self.row.saved = "Mum", True
        self.row.save()
        _, body = self.post("/api/transfers/beneficiaries/", {"access_token": self.token})
        item = body["beneficiaries"][0]
        self.assertEqual(item["name"], "JOHN DOE")
        self.assertEqual(item["initials"], "JD")
        self.assertEqual(item["display_name"], "Mum")
        self.assertTrue(item["saved"])

    def test_the_list_is_not_filtered_to_saved(self):
        # The send screen's fast path reads this list; filtering would empty it.
        _, body = self.post("/api/transfers/beneficiaries/", {"access_token": self.token})
        self.assertEqual(len(body["beneficiaries"]), 1)

    def test_a_repeat_payout_never_unsaves_or_unnames(self):
        self.row.saved, self.row.nickname = True, "Mum"
        self.row.save()
        bank = Bank.objects.create(code="gtb2", name="GTBank", bank_code="058")
        from .services import execute_payout
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}):
            execute_payout(self.user, Decimal("1000"), "0123456789", bank,
                           "JOHN DOE", channel="app")
        self.row.refresh_from_db()
        self.assertTrue(self.row.saved)
        self.assertEqual(self.row.nickname, "Mum")

    def test_a_send_names_the_row_it_just_wrote(self):
        bank = Bank.objects.create(code="gtb3", name="Access", bank_code="044")
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}):
            _, body = self.post("/api/transfers/send/", {
                "access_token": self.token, "account_number": "0777777777", "bank": "gtb3",
                "name": "MUSA ADAMU", "amount": "1000", "transaction_pin": "1234",
                "idempotency_key": "saved-beneficiary-send-1"})
        self.assertTrue(body.get("success"), body)
        row = Beneficiary.objects.get(user=self.user, account_number="0777777777")
        self.assertEqual(body["beneficiary_id"], row.id)


class PayoutFrequencyTests(TestCase):
    """A recipient earns their place in the address book.

    Every payout is remembered — that is what fills the send screen in from a
    typed account number — but being remembered is not the same as being kept.
    Keeping is the customer's own decision, or the conclusion of having paid
    somebody so many times that asking would be pedantic.
    """

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test", balance="500000")
        self.bank = Bank.objects.create(code="gtb", name="GTBank", bank_code="058")

    def pay(self):
        from .services import execute_payout
        with patch("transfers.services.payout_send",
                   return_value={"success": True, "status": "success"}):
            return execute_payout(self.user, Decimal("1000"), "0123456789", self.bank,
                                  "JOHN DOE", channel="app")

    def row(self):
        return Beneficiary.objects.get(user=self.user, account_number="0123456789")

    def test_every_payout_is_counted(self):
        for _ in range(3):
            self.pay()
        self.assertEqual(self.row().transfer_count, 3)

    def test_the_first_two_payouts_leave_the_recipient_unsaved(self):
        # Below the threshold nothing is offered and nothing is kept — the row
        # exists only to fill the send screen in when that account is typed again.
        self.pay()
        self.assertEqual(self.row().transfer_count, 1)
        self.pay()
        self.assertEqual(self.row().transfer_count, 2)
        self.assertFalse(self.row().saved)
        self.assertFalse(self.row().save_offer_sent)

    def test_the_third_payout_reaches_the_offer_threshold(self):
        self.pay(); self.pay(); self.pay()
        self.assertEqual(self.row().transfer_count, 3)
        # Reaching it is not itself the offer: the chat sends that, once, and
        # records it on the row (covered in whatsapp.tests.SavedPeopleTests).
        self.assertFalse(self.row().saved)

    def test_a_payout_never_unsaves_a_kept_recipient(self):
        self.pay()
        r = self.row(); r.saved = True; r.nickname = "Mum"; r.save()
        self.pay()
        self.assertTrue(self.row().saved)
        self.assertEqual(self.row().nickname, "Mum")

    def test_fifty_payouts_keep_the_recipient_without_asking(self):
        Beneficiary.objects.create(
            user=self.user, name="JOHN DOE", account_number="0123456789",
            bank_name="GTBank", transfer_count=50)
        self.pay()
        self.assertTrue(self.row().saved)

    def test_the_count_survives_two_payouts_settling_at_once(self):
        # Read-modify-write would lose one, and the count is what decides whether
        # somebody is offered and when they are kept outright.
        self.pay()
        Beneficiary.objects.filter(pk=self.row().pk).update(transfer_count=7)
        self.pay()
        self.assertEqual(self.row().transfer_count, 8)


class BankShortFormTests(TestCase):
    """What people actually call the banks.

    We store one name each, usually the short trading name, so the legal name off
    a statement matched nothing at all — which reads as the bank not existing
    rather than as us knowing it by another name.
    """

    def setUp(self):
        self.client = Client()
        self.user, self.token = make_user("08010000001", "ada@zitch.test")
        Bank.objects.create(code="gtb", name="GTBank", bank_code="058", active=True)
        Bank.objects.create(code="uba", name="UBA", bank_code="033", active=True)
        Bank.objects.create(code="scb", name="Standard Chartered", bank_code="068", active=True)

    def test_the_legal_name_finds_the_bank(self):
        from whatsapp.router import _match_banks
        for phrase in ("guaranty trust bank", "guaranty trust", "gtco", "gt"):
            hits = _match_banks(phrase)
            self.assertEqual([b.code for b in hits], ["gtb"], phrase)

    def test_an_initialism_finds_the_bank(self):
        from whatsapp.router import _match_banks
        self.assertEqual([b.code for b in _match_banks("scb")], ["scb"])
        self.assertEqual([b.code for b in _match_banks("united bank for africa")], ["uba"])

    def test_an_unknown_phrase_still_matches_nothing(self):
        from whatsapp.router import _match_banks
        self.assertEqual(_match_banks("not a bank at all"), [])

    def test_no_alias_is_claimed_by_two_banks(self):
        # An alias is matched exactly and wins outright, so one claimed twice
        # would silently route money to whichever sorted first.
        from .bank_aliases import BANK_ALIASES
        seen = {}
        for slug, (_short, names) in BANK_ALIASES.items():
            for n in names:
                self.assertNotIn(n, seen, f"{n!r} claimed by {seen.get(n)} and {slug}")
                seen[n] = slug

    def test_the_app_is_told_the_short_form(self):
        res = self.client.post("/api/transfers/banks/", data=json.dumps({}),
                               content_type="application/json")
        rows = {b["code"]: b for b in res.json()["banks"]}
        self.assertEqual(rows["gtb"]["short"], "GT")
        self.assertIn("guaranty trust bank", rows["gtb"]["aliases"])
        # Additive: everything a shipped build reads is still there.
        self.assertEqual(rows["gtb"]["name"], "GTBank")


class RankAccountMatchesTests(TestCase):
    """When an account number is real at more than one bank, the most probable
    bank comes first (17 Nov 2026)."""

    def setUp(self):
        self.user, self.token = make_user("08010000091", "rank@zitch.test", balance="0")
        self.other, _ = make_user("08010000092", "other@zitch.test", balance="0")
        self.third, _ = make_user("08010000093", "third@zitch.test", balance="0")
        self.acc = Bank.objects.create(code="acc", name="Access Bank", bank_code="044")
        self.gtb = Bank.objects.create(code="gtb", name="GTBank", bank_code="058")
        self.zen = Bank.objects.create(code="zen", name="Zenith Bank", bank_code="057")

    def matches(self):
        return [{"bank": "acc", "bank_name": "Access Bank", "name": "ADA EZE"},
                {"bank": "gtb", "bank_name": "GTBank", "name": "OBI OKAFOR"},
                {"bank": "zen", "bank_name": "Zenith Bank", "name": "TUNDE BELLO"}]

    def rank(self, account, user=None):
        from transfers.services import rank_account_matches
        return rank_account_matches(user or self.user, account, self.matches())

    def test_a_bank_this_customer_has_paid_comes_first(self):
        Beneficiary.objects.create(user=self.user, name="TUNDE BELLO", account_number="1000000000",
                                   bank_name="Zenith Bank", bank_code="057", transfer_count=2)
        ranked = self.rank("1000000000")
        self.assertEqual([m["bank"] for m in ranked], ["zen", "acc", "gtb"])
        self.assertTrue(ranked[0]["likely"])
        self.assertNotIn("likely", ranked[1])

    def test_more_transfers_wins_between_two_paid_banks(self):
        Beneficiary.objects.create(user=self.user, name="ADA EZE", account_number="1000000000",
                                   bank_name="Access Bank", bank_code="044", transfer_count=1)
        Beneficiary.objects.create(user=self.user, name="OBI OKAFOR", account_number="1000000000",
                                   bank_name="GTBank", bank_code="058", transfer_count=5)
        self.assertEqual([m["bank"] for m in self.rank("1000000000")], ["gtb", "acc", "zen"])

    def test_the_check_digit_wins_when_there_is_no_history(self):
        # 1000000008 passes the NUBAN check digit for GTBank (058) only.
        ranked = self.rank("1000000008")
        self.assertEqual(ranked[0]["bank"], "gtb")
        self.assertTrue(ranked[0]["likely"])

    def test_where_other_customers_send_it_breaks_a_tie(self):
        # 1000000000 passes the check digit for none of the three banks.
        for u in (self.other, self.third):
            Beneficiary.objects.create(user=u, name="TUNDE BELLO", account_number="1000000000",
                                       bank_name="Zenith Bank", bank_code="057", transfer_count=1)
        Beneficiary.objects.create(user=self.other, name="OBI OKAFOR", account_number="1000000000",
                                   bank_name="GTBank", bank_code="058", transfer_count=9)
        ranked = self.rank("1000000000")
        self.assertEqual([m["bank"] for m in ranked], ["zen", "gtb", "acc"])
        # Only the order changes: no other customer's details come back.
        self.assertEqual(set(ranked[0]), {"bank", "bank_name", "name", "likely"})

    def test_own_history_beats_the_check_digit_and_other_customers(self):
        Beneficiary.objects.create(user=self.other, name="OBI OKAFOR", account_number="1000000008",
                                   bank_name="GTBank", bank_code="058", transfer_count=40)
        Beneficiary.objects.create(user=self.user, name="ADA EZE", account_number="1000000008",
                                   bank_name="Access Bank", bank_code="044", transfer_count=1)
        self.assertEqual([m["bank"] for m in self.rank("1000000008")], ["acc", "gtb", "zen"])

    def test_no_signal_keeps_the_order_and_claims_nothing(self):
        ranked = self.rank("1000000000")
        self.assertEqual([m["bank"] for m in ranked], ["acc", "gtb", "zen"])
        self.assertFalse(any(m.get("likely") for m in ranked))

    def test_a_single_match_is_left_alone(self):
        from transfers.services import rank_account_matches
        one = [{"bank": "gtb", "bank_name": "GTBank", "name": "OBI OKAFOR"}]
        self.assertEqual(rank_account_matches(self.user, "1000000008", one), one)

    def test_resolve_returns_the_most_probable_bank_first(self):
        Beneficiary.objects.create(user=self.user, name="TUNDE BELLO", account_number="1000000000",
                                   bank_name="Zenith Bank", bank_code="057", transfer_count=3)
        with patch("transfers.views.detect_account_banks", return_value=self.matches()):
            res = Client().post("/api/transfers/resolve/", data=json.dumps(
                {"access_token": self.token, "account_number": "1000000000"}), content_type="application/json")
        body = res.json()
        self.assertEqual(res.status_code, 200)
        self.assertEqual([m["bank"] for m in body["matches"]], ["zen", "acc", "gtb"])
        self.assertEqual(body["bank"], "zen")
        self.assertEqual(body["name"], "TUNDE BELLO")

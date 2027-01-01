"""The verified holder on the ledger row is the name the biller is given.

WhatsApp now sends the meter or smartcard holder with the payment, but it is not
the only way a bill is paid: the app's electricity and cable screens send neither
phone nor name, and anything a caller leaves out is taken from the customer whose
row is being paid. That fallback named the payer, so an app bill went out under
the account holder's name even though the row itself already recorded the holder
the biller had verified.

The row is the record of what was confirmed, so the row's holder comes first and
the payer remains the last resort.
"""
from decimal import Decimal

from django.test import TestCase

from utility import providers


class BillHolderFromRowTests(TestCase):
    def _row(self, meta: dict):
        from wallet.models import Transaction
        from wallet.tests import make_user

        user, _ = make_user("08030000021", "payer@example.test", balance="5000")
        user.first_name, user.last_name = "Tunde", "Bakare"
        user.save(update_fields=["first_name", "last_name"])
        return Transaction.objects.create(
            user=user, amount=Decimal("1000"), direction=Transaction.OUT,
            service="electricity", reference="ZTCH0000000HOLDER",
            idempotency_key="bill-holder-1", transaction_status=Transaction.PENDING,
            meta={"vas_rail": "wema", "vas_type": "bills", **meta})

    def test_the_rows_verified_holder_is_named(self):
        self._row({"customer_name": "ADANNA EZE"})
        self.assertEqual(providers._bill_payer("ZTCH0000000HOLDER")["holder"], "ADANNA EZE")

    def test_a_row_without_one_names_nobody(self):
        self._row({})
        self.assertEqual(providers._bill_payer("ZTCH0000000HOLDER")["holder"], "")

    def test_the_payer_is_still_read_for_email_and_name(self):
        self._row({"customer_name": "ADANNA EZE"})
        payer = providers._bill_payer("ZTCH0000000HOLDER")
        self.assertEqual(payer["name"], "Tunde Bakare")
        self.assertEqual(payer["email"], "payer@example.test")

    def test_an_unknown_reference_has_no_holder(self):
        self.assertEqual(providers._bill_payer("ZTCHNOSUCHREF")["holder"], "")
        self.assertEqual(providers._bill_payer(None)["holder"], "")

    def test_the_holder_is_read_from_either_spelling_on_the_row(self):
        # WhatsApp writes both `customer_name` and `customer`; the app's own rows
        # have carried one or the other over time.
        self._row({"customer": "ADANNA EZE"})
        self.assertEqual(providers._bill_payer("ZTCH0000000HOLDER")["holder"], "ADANNA EZE")

    def test_the_receipt_placeholder_is_not_a_holder(self):
        self._row({"customer_name": "Verified customer"})
        self.assertEqual(providers._bill_payer("ZTCH0000000HOLDER")["holder"], "")

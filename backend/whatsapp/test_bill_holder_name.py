"""The name on a bill is the person the bill belongs to.

Wema's PayBill takes ``customerName``. We sent the Zitch account holder's name
for every bill, so a prepaid meter registered to someone else — a landlord's
meter, a parent's, a shop's — was paid under the name of whoever happened to be
holding the phone. The biller files that name against the meter.

The verified holder is already in hand: the meter or smartcard is checked with
the biller before anything is confirmed, and the name that check returns is shown
on the confirm card and the receipt as "Customer". It simply never reached the
payment.
"""
from unittest.mock import patch

from django.test import SimpleTestCase

from whatsapp import router


class Payer:
    """Stands in for the Zitch account holder paying the bill."""
    first_name = "Tunde"
    last_name = "Bakare"
    email = "tunde@example.test"


MSISDN = "2348030000001"


class BillContactTests(SimpleTestCase):
    def test_the_verified_holder_is_the_name_on_the_bill(self):
        got = router._bill_contact(Payer(), MSISDN, holder="ADANNA EZE")
        self.assertEqual(got["name"], "ADANNA EZE")

    def test_the_payer_still_supplies_the_email_and_phone(self):
        got = router._bill_contact(Payer(), MSISDN, holder="ADANNA EZE")
        self.assertEqual(got["email"], "tunde@example.test")
        self.assertEqual(got["phone"], MSISDN)

    def test_without_a_verified_holder_the_payer_is_named(self):
        # Unchanged behaviour: the app's own electricity screen sends no holder.
        got = router._bill_contact(Payer(), MSISDN)
        self.assertEqual(got["name"], "Tunde Bakare")

    def test_the_receipt_placeholder_is_not_a_name(self):
        # "Verified customer" is what the receipt prints when the biller returned
        # no name. Sending it as customerName would file a bill under a phrase.
        got = router._bill_contact(Payer(), MSISDN, holder="Verified customer")
        self.assertEqual(got["name"], "Tunde Bakare")

    def test_a_blank_holder_falls_back_to_the_payer(self):
        for holder in ("", "   ", None):
            with self.subTest(holder=holder):
                got = router._bill_contact(Payer(), MSISDN, holder=holder)
                self.assertEqual(got["name"], "Tunde Bakare")


class PendingAction:
    """The confirmed bill, as the chat holds it while it waits for the PIN."""

    def __init__(self, payload):
        self.payload = payload


def _purchase_payload(pa) -> dict:
    """What the bill handler hands the rail, without running the money path."""
    sent = {}

    def capture(service_id, payload, reference=""):
        sent.update(payload)
        return {"success": True, "status": "SUCCESS", "reference": reference}

    def run(pa_, user, msisdn, total, label, purchase, rows, **kw):
        purchase("ZTCHTEST")
        return ""

    with patch.object(router, "vtu_purchase", side_effect=capture), \
         patch.object(router, "_run_vtu", side_effect=run), \
         patch.object(router, "bill_charge", return_value=0):
        router._exec_electricity(pa, Payer(), MSISDN)
    return sent


class ElectricityNameTests(SimpleTestCase):
    def test_the_meter_holder_is_sent_to_the_biller(self):
        sent = _purchase_payload(PendingAction({
            "amount": "1000", "disco": "1", "meter": "45058723664",
            "meter_type": "prepaid", "customer": "ADANNA EZE",
        }))
        self.assertEqual(sent.get("name"), "ADANNA EZE")

    def test_an_unnamed_meter_is_paid_under_the_payer(self):
        sent = _purchase_payload(PendingAction({
            "amount": "1000", "disco": "1", "meter": "45058723664",
            "meter_type": "prepaid",
        }))
        self.assertEqual(sent.get("name"), "Tunde Bakare")


class CableNameTests(SimpleTestCase):
    """A smartcard is registered to a household, not to whoever tops it up."""

    def _sent(self, payload) -> dict:
        sent = {}

        def capture(service_id, body, reference=""):
            sent.update(body)
            return {"success": True, "status": "SUCCESS", "reference": reference}

        def run(pa_, user, msisdn, total, label, purchase, rows, **kw):
            purchase("ZTCHTEST")
            return ""

        with patch.object(router, "vtu_purchase", side_effect=capture), \
             patch.object(router, "_run_vtu", side_effect=run):
            router._exec_cable(PendingAction(payload), Payer(), MSISDN)
        return sent

    def test_the_smartcard_holder_is_sent_to_the_provider(self):
        sent = self._sent({"prov": "1", "iuc": "1234567890", "plan_code": "dstv-padi",
                           "plan_name": "Padi", "price": "4400", "customer": "ADANNA EZE"})
        self.assertEqual(sent.get("name"), "ADANNA EZE")

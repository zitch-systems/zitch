"""A product the provider refuses again and again reaches the operator.

From production, 6 to 9 December 2026: Wema answered every airtime purchase with
HTTP 400 "Something went wrong. Please try again", right after approving our
authorization callback. Eight purchases were refused and refunded over three
days and nobody was told, because the wording matched neither the empty-float
alert nor the authentication alert.
"""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from wallet.models import Transaction
from wallet.services import (_CUSTOMER_FIXABLE_RE, credit, get_or_create_wallet,
                             run_provider_purchase)

User = get_user_model()
WENT_WRONG = {"success": False, "status": "REFUSED_400",
              "message": "Something went wrong. Please try again"}
DELIVERED = {"success": True}


class RefusalRunAlertTests(TestCase):
    def setUp(self):
        cache.clear()
        self.users = []
        for n in range(3):
            user = User.objects.create(
                username=f"run{n}", phone=f"0801111444{n}", email=f"run{n}@zitch.test",
                first_name="Ada", last_name="Eze", tier=1, email_verified=True,
                phone_verified=True, bvn_verified=True, nin_verified=True)
            get_or_create_wallet(user)
            credit(user, Decimal("5000.00"), "test-topup")
            self.users.append(user)
        patcher = mock.patch("utility.alerts.alert")
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    def _buy(self, user=None, service="Airtime - MTN", result=WENT_WRONG):
        provider = mock.Mock(return_value=result)
        return run_provider_purchase(user or self.users[0], Decimal("500.00"),
                                     service, {}, provider)

    def _run_alerts(self):
        return [c for c in self.alert.call_args_list
                if c.kwargs.get("dedupe", "").startswith("vas-refusal-run:")]

    def test_the_third_refusal_in_a_row_emails_the_operator_with_the_references(self):
        refs = [self._buy(user)[1].reference for user in self.users]

        sent = self._run_alerts()
        self.assertEqual(len(sent), 1)
        message, context = sent[0].args[0], sent[0].kwargs
        self.assertIn("Every airtime purchase since", message)
        self.assertIn("3 in a row, none delivered", message)
        self.assertEqual(context["product"], "airtime")
        self.assertEqual(context["refusals"], 3)
        self.assertEqual(context["customers"], 3)
        self.assertEqual(context["recent_references"], refs)
        self.assertEqual(context["provider_said"], "Something went wrong. Please try again")
        self.assertEqual(context["level"], "error")
        self.assertEqual(context["dedupe"], "vas-refusal-run:airtime")

    def test_every_customer_is_still_refunded(self):
        for user in self.users:
            status, txn, _ = self._buy(user)
            self.assertEqual(status, "failed")
            txn.refresh_from_db()
            self.assertEqual(txn.transaction_status, Transaction.FAILED)
            self.assertEqual(get_or_create_wallet(user).balance, Decimal("5000.00"))

    def test_two_refusals_are_not_yet_a_run(self):
        self._buy()
        self._buy()
        self.assertEqual(self._run_alerts(), [])

    def test_a_purchase_delivered_late_ends_the_run_too(self):
        # Pending at first, then delivered by the bank's callback or a requery:
        # that is a delivery, so the refusals before it are not "in a row".
        from wallet.services import settle_or_refund

        self._buy()
        self._buy()
        _, pending, _ = self._buy(result={"success": False, "pending": True})
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(settle_or_refund(pending, DELIVERED), "success")
        self._buy()
        self._buy()
        self.assertEqual(self._run_alerts(), [])

    def test_a_delivered_purchase_ends_the_run(self):
        self._buy()
        self._buy()
        status, _txn, _ = self._buy(result=DELIVERED)
        self.assertEqual(status, "success")
        self._buy()
        self._buy()
        self.assertEqual(self._run_alerts(), [])
        self._buy()
        self.assertEqual(len(self._run_alerts()), 1)

    def test_one_customer_retrying_counts_too(self):
        # A product that refuses the only customer trying it is still not selling.
        for _ in range(3):
            self._buy(self.users[0])
        self.assertEqual(self._run_alerts()[0].kwargs["customers"], 1)

    def test_refusals_the_customer_can_fix_neither_count_nor_end_the_run(self):
        self._buy()
        self._buy(result={"success": False, "message": "Invalid phone number for MTN"})
        self._buy(result={"success": False, "message": "Invalid phone number for MTN"})
        self.assertEqual(self._run_alerts(), [])
        self._buy()
        self._buy()
        self.assertEqual(len(self._run_alerts()), 1)
        self.assertEqual(self._run_alerts()[0].kwargs["refusals"], 3)

    def test_refusals_another_alert_already_emails_are_left_to_it(self):
        # "Authentication Failed" has its own email and pauses the product.
        self._buy(service="Data - MTN 1GB",
                  result={"success": False, "message": "Authentication Failed"})
        self.assertIsNone(cache.get("vas:refusal-run:data"))

    def test_each_product_keeps_its_own_run(self):
        self._buy(service="Airtime - MTN")
        self._buy(service="Data - MTN 1GB")
        self._buy(service="Airtime - Glo")
        self.assertEqual(self._run_alerts(), [])
        self.assertEqual(cache.get("vas:refusal-run:airtime")["count"], 2)
        self.assertEqual(cache.get("vas:refusal-run:data")["count"], 1)

    def test_an_alert_that_fails_does_not_break_the_purchase(self):
        self.alert.side_effect = RuntimeError("email down")
        for user in self.users:
            status, _txn, _ = self._buy(user)
            self.assertEqual(status, "failed")
        self.assertEqual(get_or_create_wallet(self.users[2]).balance, Decimal("5000.00"))

    @override_settings(VAS_REFUSAL_RUN_ALERT=0)
    def test_the_alert_can_be_switched_off(self):
        for user in self.users:
            self._buy(user)
        self.assertEqual(self._run_alerts(), [])
        self.assertIsNone(cache.get("vas:refusal-run:airtime"))


class CustomerFixableWordingTests(SimpleTestCase):
    def test_the_customers_own_details(self):
        for said in ("Invalid phone number for MTN", "Meter number not found",
                     "Smartcard number is invalid", "Customer account does not exist",
                     "Wrong meter number", "Not a valid phone number"):
            with self.subTest(said=said):
                self.assertTrue(_CUSTOMER_FIXABLE_RE.search(said))

    def test_the_banks_or_ours(self):
        for said in ("Something went wrong. Please try again", "Invalid request",
                     "Request failed", "Transaction could not be processed",
                     "An error occurred"):
            with self.subTest(said=said):
                self.assertIsNone(_CUSTOMER_FIXABLE_RE.search(said))

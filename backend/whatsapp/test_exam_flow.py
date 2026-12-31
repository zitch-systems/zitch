from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings

from exams.models import ExamProduct
from wallet.services import get_or_create_wallet
from whatsapp import router
from whatsapp.models import PendingAction
from whatsapp.test_flows import MSISDN, _make_user


@override_settings(TESTING=True)
class WhatsAppExamPinTests(TestCase):
    def setUp(self):
        # These cover the guided flow itself, so the rail is taken as able to
        # sell the product; ExamRoutingTests below covers the rail check.
        self.enterContext(patch("exams.views.exam_routable", return_value=True))
        self.user = _make_user(balance="10000")
        self.product = ExamProduct.objects.create(
            code="waec", name="WAEC", description="Result Checker PIN",
            price=Decimal("3500"), service_id="waec-registration", active=True)

    def test_shared_exam_name_requires_a_number(self):
        ExamProduct.objects.create(code="waec-reg", name="WAEC", description="Registration",
                                   price=Decimal("4000"), active=True)
        choices = ["waec", "waec-reg"]
        self.assertIsNone(router._exam_product("WAEC", choices))
        self.assertEqual(router._exam_product("2", choices).code, "waec-reg")

    @patch.object(router, "reply")
    def test_exam_repriced_after_confirmation_is_not_purchased(self, reply):
        router._start_exam(self.user, MSISDN)
        pa = PendingAction.objects.get(msisdn=MSISDN)
        for answer in ("1", "2", "me"):
            router._advance_exam(pa, self.user, MSISDN, answer)
            pa.refresh_from_db()
        self.product.price = Decimal("4000")
        self.product.save()
        with patch.object(router, "run_provider_purchase") as purchase:
            outcome = router._exec_exam(pa, self.user, MSISDN)
        self.assertIn("bill total changed", outcome)
        purchase.assert_not_called()

    def test_exam_pin_is_a_numbered_menu_action(self):
        self.assertIn("*5.*  🎓  Exam PIN", router.menu_text())

    @patch.object(router, "reply")
    def test_the_guided_flow_collects_product_quantity_and_phone(self, reply):
        router._start_exam(self.user, MSISDN)
        pa = PendingAction.objects.get(msisdn=MSISDN)
        self.assertEqual(pa.state, "product")
        router._advance_exam(pa, self.user, MSISDN, "1")
        pa.refresh_from_db()
        self.assertEqual(pa.state, "quantity")
        router._advance_exam(pa, self.user, MSISDN, "2")
        pa.refresh_from_db()
        self.assertEqual(pa.state, "phone")

        router._advance_exam(pa, self.user, MSISDN, "me")
        pa.refresh_from_db()
        self.assertEqual(pa.payload["amount"], "7000.00")
        confirm = reply.call_args[0][1]
        self.assertIn("Confirm Exam PIN", confirm)
        self.assertIn("Available balance ₦10,000.00", confirm)

    @patch.object(router, "reply_receipt")
    @patch.object(router, "vtu_purchase",
                  return_value={"success": True, "pins": ["WAEC-ABC-123"]})
    def test_success_debits_once_and_delivers_the_pin(self, purchase, receipt):
        pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="exam", state="pin",
            payload={
                "pin_attempts": 0, "exam_code": "waec", "exam_name": "WAEC",
                "description": "Result Checker PIN", "service_id": "waec-registration",
                "quantity": 1, "phone": self.user.phone, "unit_price": "3500.00",
                "amount": "3500.00", "meta": {"exam": "waec"},
            },
            expires_at=router.timezone.now() + router.FLOW_TTL,
        )
        outcome = router._exec_exam(pa, self.user, MSISDN)
        self.assertEqual(get_or_create_wallet(self.user).balance, Decimal("6500"))
        self.assertIn("successful", str(outcome))
        self.assertIn("WAEC-ABC-123", str(receipt.call_args))
        # The PIN is also a message of its own: a picture cannot be copied from,
        # and the receipt no longer carries any text.
        after = receipt.call_args.kwargs["after"]
        self.assertIn("PIN: WAEC-ABC-123", after)
        self.assertNotIn("WAEC-ABC-123", router.redact_outbound_log(after))
        purchase.assert_called_once()

    @patch.object(router, "reply")
    def test_jamb_asks_for_and_checks_the_profile_id(self, reply):
        from exams import views as exam_rules

        self.product.active = False
        self.product.save()
        ExamProduct.objects.create(code="jamb", name="JAMB", description="UTME PIN",
                                   price=Decimal("6200"), service_id="jamb", active=True)
        router._start_exam(self.user, MSISDN)
        pa = PendingAction.objects.get(msisdn=MSISDN)
        with patch.object(exam_rules.vtpass, "selected", return_value=True), \
             patch.object(exam_rules, "vtu_verify_customer",
                          return_value={"success": True}) as verify:
            router._advance_exam(pa, self.user, MSISDN, "1")
            pa.refresh_from_db()
            self.assertEqual(pa.state, "profile")
            router._advance_exam(pa, self.user, MSISDN, "12345")
            pa.refresh_from_db()
            self.assertEqual(pa.state, "profile")
            router._advance_exam(pa, self.user, MSISDN, "1234567890")
            pa.refresh_from_db()
        verify.assert_called_once_with("jamb", "1234567890")
        # One PIN per candidate: no quantity question.
        self.assertEqual(pa.state, "phone")
        self.assertEqual(pa.payload["quantity"], 1)
        router._advance_exam(pa, self.user, MSISDN, "me")
        pa.refresh_from_db()
        self.assertEqual(pa.payload["meta"]["profile_id"], "1234567890")

    @patch.object(router, "reply")
    def test_waec_registration_on_vtpass_is_one_pin(self, reply):
        from exams import views as exam_rules

        router._start_exam(self.user, MSISDN)
        pa = PendingAction.objects.get(msisdn=MSISDN)
        with patch.object(exam_rules.vtpass, "selected", return_value=True):
            router._advance_exam(pa, self.user, MSISDN, "1")
            pa.refresh_from_db()
        self.assertEqual(pa.state, "phone")
        self.assertEqual(pa.payload["quantity"], 1)

    @patch.object(router, "reply_receipt")
    @patch.object(router, "vtu_purchase", return_value={"success": True, "pins": ["J-1"]})
    def test_jamb_purchase_sends_the_profile_id(self, purchase, receipt):
        ExamProduct.objects.create(code="jamb", name="JAMB", description="UTME PIN",
                                   price=Decimal("3500"), service_id="jamb")
        pa = PendingAction.objects.create(
            user=self.user, msisdn=MSISDN, action_type="exam", state="pin",
            payload={
                "pin_attempts": 0, "exam_code": "jamb", "exam_name": "JAMB",
                "description": "UTME PIN", "service_id": "jamb", "profile_id": "1234567890",
                "quantity": 1, "phone": self.user.phone, "unit_price": "3500.00",
                "amount": "3500.00", "meta": {"exam": "jamb"},
            },
            expires_at=router.timezone.now() + router.FLOW_TTL,
        )
        router._exec_exam(pa, self.user, MSISDN)
        body = purchase.call_args.args[1]
        self.assertEqual(body["billersCode"], "1234567890")
        self.assertEqual(body["profile_id"], "1234567890")


@override_settings(TESTING=True)
class ExamRoutingTests(TestCase):
    """An exam the active rail cannot sell must not be offered: buying it meant
    a debit and then a refund."""

    def setUp(self):
        self.user = _make_user(balance="10000")
        ExamProduct.objects.create(code="waec", name="WAEC", description="Result Checker PIN",
                                   price=Decimal("3500"), service_id="waec", active=True)
        ExamProduct.objects.create(code="neco", name="NECO", description="Result Token",
                                   price=Decimal("1300"), service_id="neco-result", active=True)

    @patch("utility.vtpass.selected", return_value=False)
    @patch.object(router, "reply")
    def test_bank_rail_offers_no_exam_and_debits_nothing(self, reply, _selected):
        router._start_exam(self.user, MSISDN)
        self.assertFalse(PendingAction.objects.filter(msisdn=MSISDN).exists())
        self.assertIn("not been debited", reply.call_args[0][1])

    @patch("utility.vtpass.selected", return_value=True)
    @patch.object(router, "_blocked_from_spending", return_value=False)
    @patch.object(router, "reply")
    def test_vtpass_offers_only_what_it_can_sell(self, reply, _blocked, _selected):
        router._start_exam(self.user, MSISDN)
        pa = PendingAction.objects.get(msisdn=MSISDN)
        self.assertEqual(pa.payload["product_choices"], ["waec"])

    @patch("utility.vtpass.selected", return_value=True)
    def test_app_list_hides_neco_on_vtpass(self, _selected):
        from exams import views
        listed = [p.code for p in ExamProduct.objects.filter(active=True) if views.exam_routable(p)]
        self.assertEqual(listed, ["waec"])

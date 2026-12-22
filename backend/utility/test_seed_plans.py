"""seed_plans runs on every deploy (predeploy.sh). It must not undo what an
operator changed in admin: a price that follows the provider, a product or
platform switched off, a corrected provider service id."""
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from betting.models import BettingPlatform
from exams.models import ExamProduct
from utility import vtpass
from utility.models import DataPlan


def _seed():
    call_command("seed_plans", stdout=StringIO())


class ReseedKeepsOperatorChangesTests(TestCase):
    def test_exam_price_and_switch_off_survive_a_redeploy(self):
        _seed()
        ExamProduct.objects.filter(code="jamb").update(price=Decimal("7000"), active=False)
        _seed()
        jamb = ExamProduct.objects.get(code="jamb")
        self.assertEqual(jamb.price, Decimal("7000"))
        self.assertFalse(jamb.active)

    def test_data_plan_price_and_switch_off_survive_a_redeploy(self):
        _seed()
        DataPlan.objects.filter(plan_code="mtn-sme-1500").update(price=Decimal("1100"), active=False)
        _seed()
        plan = DataPlan.objects.get(plan_code="mtn-sme-1500")
        self.assertEqual(plan.price, Decimal("1100"))
        self.assertFalse(plan.active)

    def test_betting_switch_off_survives_a_redeploy(self):
        _seed()
        BettingPlatform.objects.filter(code="bet9ja").update(active=False)
        _seed()
        self.assertFalse(BettingPlatform.objects.get(code="bet9ja").active)

    def test_a_retired_bank_stays_retired(self):
        from transfers.models import Bank

        _seed()
        code = Bank.objects.filter(popular=False).first().code
        Bank.objects.filter(code=code).update(active=False, name="Old")
        _seed()
        bank = Bank.objects.get(code=code)
        self.assertFalse(bank.active)
        self.assertNotEqual(bank.name, "Old")

    def test_names_still_follow_the_seed(self):
        _seed()
        ExamProduct.objects.filter(code="jamb").update(name="Old")
        _seed()
        self.assertEqual(ExamProduct.objects.get(code="jamb").name, "JAMB")


class WaecIsTheResultCheckerTests(TestCase):
    def test_new_waec_row_is_the_result_checker(self):
        _seed()
        waec = ExamProduct.objects.get(code="waec")
        self.assertEqual(vtpass._exam(waec.service_id), ("waec", "waecdirect"))

    def test_old_registration_mapping_is_corrected(self):
        ExamProduct.objects.create(code="waec", name="WAEC", description="Result Checker PIN",
                                   price=Decimal("3500"), service_id="waec-registration")
        _seed()
        self.assertEqual(ExamProduct.objects.get(code="waec").service_id, "waec")

    def test_an_operator_choice_is_left_alone(self):
        ExamProduct.objects.create(code="waec", name="WAEC", description="Result Checker PIN",
                                   price=Decimal("3500"), service_id="waecdirect-custom")
        _seed()
        self.assertEqual(ExamProduct.objects.get(code="waec").service_id, "waecdirect-custom")

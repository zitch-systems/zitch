"""seed_plans runs on every deploy: it must only create what is missing.

It used to rewrite price, service id and the active flag on every deploy, which
reverted operator fixes and kept every betting platform on a service id the
bill router cannot resolve.
"""
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from betting.models import BettingPlatform
from exams.models import ExamProduct
from utility.models import DataPlan


def _seed():
    call_command("seed_plans", stdout=StringIO())


class SeedPlansPreservesOperatorChangesTests(TestCase):
    def test_a_fresh_seed_routes_betting_and_exams_correctly(self):
        _seed()
        bet9ja = BettingPlatform.objects.get(code="bet9ja")
        self.assertEqual(bet9ja.service_id, "bet9ja-betting")
        self.assertEqual(bet9ja.routing_service_id, "bet9ja-betting")
        self.assertEqual(ExamProduct.objects.get(code="waec").service_id, "waec")
        self.assertFalse(ExamProduct.objects.get(code="neco").active)
        self.assertFalse(ExamProduct.objects.get(code="nabteb").active)

    def test_reseeding_keeps_operator_prices_service_ids_and_switches(self):
        _seed()
        plan = DataPlan.objects.get(plan_code="mtn-sme-1500")
        plan.price = Decimal("1234")
        plan.active = False
        plan.save()
        BettingPlatform.objects.filter(code="sporty").update(
            service_id="sportybet-betting", active=False)
        ExamProduct.objects.filter(code="jamb").update(price=Decimal("7000"), active=False)

        _seed()

        plan.refresh_from_db()
        self.assertEqual(plan.price, Decimal("1234"))
        self.assertFalse(plan.active)
        sporty = BettingPlatform.objects.get(code="sporty")
        self.assertEqual(sporty.service_id, "sportybet-betting")
        self.assertFalse(sporty.active)
        jamb = ExamProduct.objects.get(code="jamb")
        self.assertEqual(jamb.price, Decimal("7000"))
        self.assertFalse(jamb.active)

    def test_a_legacy_bare_code_still_routes_to_the_betting_biller(self):
        platform = BettingPlatform(code="bet9ja", name="Bet9ja", service_id="bet9ja")
        self.assertEqual(platform.routing_service_id, "bet9ja-betting")
        platform.service_id = ""
        self.assertEqual(platform.routing_service_id, "bet9ja-betting")

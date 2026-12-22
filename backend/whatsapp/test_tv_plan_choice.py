"""Choosing a TV package by name, with the packages DStv and GOtv sell since November 2026."""
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from utility.models import CablePlan
from whatsapp import router


class TvPlanChoiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_plans", stdout=StringIO())
        CablePlan.objects.filter(active=True).update(wema_code="1")

    def pick(self, provider, text):
        plan = router._pick_described(text, list(CablePlan.available_for_provider(provider)))  # noqa: SLF001
        return plan and plan.cable_plan_code

    def test_a_package_is_chosen_by_name_price_or_size(self):
        for provider, text, code in (("1", "GOtv Easy", "gotv-easy"), ("1", "gotv sports please", "gotv-sports"),
                                     ("1", "the cheapest", "gotv-easy"), ("1", "the biggest", "gotv-sports"),
                                     ("2", "DStv Premium", "dstv-premium"), ("2", "11000", "dstv-select"),
                                     ("3", "StarTimes Super (Dish)", "startimes-super-dish")):
            with self.subTest(text=text):
                self.assertEqual(self.pick(provider, text), code)

    def test_a_package_no_longer_sold_is_never_swapped_for_another(self):
        for provider, text in (("1", "GOtv Max"), ("1", "max"), ("1", "gotv jolli"), ("2", "DStv Compact Plus"),
                               ("3", "StarTimes Nova")):
            with self.subTest(text=text):
                self.assertIsNone(self.pick(provider, text))

    def test_each_provider_fits_one_chat_list(self):
        for provider in "123":
            self.assertLessEqual(CablePlan.available_for_provider(provider).count(), 8)

"""vas_routable: asked before any debit, so a purchase with no rail is refused up front."""
from unittest.mock import patch

from django.test import TestCase

from utility.catalogue_fixtures import map_billers
from utility.providers import vas_routable


class VasRoutableTests(TestCase):
    def test_bank_rail_answers_per_product(self):
        self.assertTrue(vas_routable("mtn-airtime", {"amount": "100"}))
        self.assertFalse(vas_routable("waec-pin", {}))
        self.assertFalse(vas_routable("bet9ja-betting", {"amount": "100"}))
        map_billers("bet9ja-betting")
        self.assertTrue(vas_routable("bet9ja-betting", {"amount": "100"}))
        self.assertFalse(vas_routable("bet9ja-betting", {}))

    def test_vtpass_rail_makes_its_own_decision(self):
        with patch("utility.vtpass.selected", return_value=True):
            self.assertTrue(vas_routable("waec-pin", {}))

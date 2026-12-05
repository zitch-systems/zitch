"""Provider choices must remain reachable through chat and the secure form."""
from unittest.mock import patch

from django.test import TestCase

from utility import vtpass
from utility.views import DISCO_NAMES
from whatsapp import release2, router


class ElectricityJourneyTests(TestCase):
    def test_every_disco_routes_to_a_supported_vtpass_service(self):
        self.assertEqual(len(DISCO_NAMES), 12)
        for name in DISCO_NAMES.values():
            self.assertIn(f"{name.lower()}-electric", vtpass.ELECTRICITY)
        self.assertEqual([row["id"] for row in release2._disco_options()], list(DISCO_NAMES))

    def test_new_provider_names_and_abbreviations_select_the_same_biller(self):
        for name, expected in (("Aba Electric", "10"), ("APLE", "10"),
                               ("Benin Electric", "11"), ("BEDC", "11"),
                               ("Yola Electric", "12"), ("YEDC", "12")):
            with self.subTest(name=name):
                self.assertEqual(router._disco_id(name), expected)

    def test_chat_lists_deliver_all_twelve_ids_without_silent_truncation(self):
        with patch("whatsapp.providers.wa_live", return_value=True), \
             patch.object(router, "send_list", return_value={"success": True}) as lists, \
             patch.object(router, "reply_buttons") as buttons, \
             patch.object(router, "_log_out"):
            router.reply_list("2348010000001", "Which disco?", router._DISCO_ROWS,
                              button_label="Choose disco")
        self.assertEqual(len(lists.call_args.args[2]), 10)
        delivered = [r[0] for r in lists.call_args.args[2]]
        delivered += [r[0] for r in buttons.call_args.args[2]]
        self.assertEqual(delivered, list(DISCO_NAMES))
        self.assertIn("(1/2)", lists.call_args.args[1])
        self.assertIn("(2/2)", buttons.call_args.args[1])


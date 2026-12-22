"""Choosing from the bank's own data plans, which are too many to list in a chat."""
from decimal import Decimal
from types import SimpleNamespace

from django.test import TestCase

from utility.models import DataPlan
from whatsapp import router
from whatsapp.models import PendingAction, WaMessageLog, WhatsAppLink
from whatsapp.release3 import vtu_plan_screen
from whatsapp.tests import MSISDN, make_user


def _plan(code, name, days, price):
    return DataPlan.objects.create(network="2", plan_type="1", plan_code=f"wema:2:{code}", name=name,
                                   validity=f"{days} days", price=Decimal(price), wema_code=str(code))


class DataPlanChoiceTests(TestCase):
    def setUp(self):
        self.user, _ = make_user(phone="08051234567")
        WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN, status=WhatsAppLink.ACTIVE)
        for n in range(6):
            _plan(100 + n, f"{n + 1}.5GB + 1GB YT Night", 30, 1000 + 500 * n)
            _plan(200 + n, f"{n + 1}.5GB", 7, 700 + 300 * n)
        _plan(300, "20GB", 30, 9000)
        router._start_data(self.user, MSISDN)  # noqa: SLF001

    def say(self, text):
        router.handle_inbound(MSISDN, text)
        return PendingAction.objects.get(msisdn=MSISDN, action_type="data").payload

    def last_reply(self):
        return WaMessageLog.objects.filter(msisdn=MSISDN, direction=WaMessageLog.OUT).latest("pk").text

    def test_the_list_is_short_and_says_how_to_reach_the_rest(self):
        text = self.last_reply()
        self.assertIn("type a size, for example *3GB*", text)
        self.assertIn("1  1.5GB · 30 days - ₦1,000.00 · plus 1GB YT Night", text)
        self.assertEqual(len(PendingAction.objects.get(msisdn=MSISDN).payload["plan_choices"]), 8)

    def test_a_typed_size_finds_a_plan_that_is_not_on_the_list(self):
        listed = PendingAction.objects.get(msisdn=MSISDN).payload["plan_choices"]
        self.assertNotIn("wema:2:300", listed)
        self.assertEqual(self.say("20GB")["plan_code"], "wema:2:300")

    def test_several_plans_of_one_size_are_offered_not_guessed(self):
        payload = self.say("6.5gb")
        self.assertNotIn("plan_code", payload)
        self.assertEqual(payload["plan_choices"], ["wema:2:105", "wema:2:205"])
        self.assertIn("Which of these?", self.last_reply())
        self.assertEqual(self.say("2")["plan_code"], "wema:2:205")

    def test_the_validity_or_price_settles_it(self):
        for text, code in (("6.5GB for 7 days", "wema:2:205"), ("6.5gb monthly", "wema:2:105"),
                           ("6.5gb for 2200", "wema:2:205")):
            with self.subTest(text=text):
                PendingAction.objects.filter(msisdn=MSISDN).delete()
                router._start_data(self.user, MSISDN)  # noqa: SLF001
                self.assertEqual(self.say(text)["plan_code"], code)

    def test_the_right_size_for_another_length_is_offered_not_chosen(self):
        payload = self.say("20GB for 7 days")
        self.assertNotIn("plan_code", payload)
        self.assertEqual(payload["plan_choices"], ["wema:2:300"])
        self.assertIn("20GB · 30 days", self.last_reply())

    def test_a_size_is_never_read_as_part_of_another(self):
        """ "5GB" used to pick the 1.5GB plan, and "1GB" a plan with a 1GB bonus."""
        for text in ("5GB", "1GB"):
            with self.subTest(text=text):
                self.assertNotIn("plan_code", self.say(text))
        item = SimpleNamespace(name="1.5GB + 1GB YT Night", validity="30 days", price=1000)
        self.assertIsNone(router._pick_described("5GB", [item]))  # noqa: SLF001
        self.assertIs(router._pick_described("1.5GB", [item]), item)  # noqa: SLF001

    def test_the_whole_plan_is_named_before_paying(self):
        payload = self.say("1")
        self.assertEqual((payload["plan_name"], payload["validity"]), ("1.5GB + 1GB YT Night", "30 days"))
        self.assertIn("1.5GB + 1GB YT Night · 30 days", self.last_reply())

    def test_the_form_shows_what_comes_with_each_plan(self):
        rows = vtu_plan_screen(SimpleNamespace(payload={"net": "2"}, pk=1))["data"]["plans"]
        self.assertEqual(rows[0], {"id": "wema:2:100", "title": "1.5GB · 30 days",
                                   "description": "₦1,000.00 · plus 1GB YT Night"})
        self.assertEqual(len(rows), 13)

"""What the assistant answers, from two real chats on 27 Dec 2026.

1. A customer whose keyboard types in a "fancy" font asked for their balance and
   then "am waiting for you". Every fancy letter was thrown away, so both read as
   an empty thumbs-up and got "Reply menu whenever you need anything".
2. A customer half-way through signing up sent a picture of a page that would not
   open, and was told about a browser fault and to open the app.
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.test import SimpleTestCase
from django.utils import timezone

from common.text import plain_letters

from . import ai, media, router
from .models import SystemSetting, WaMessageLog, WhatsAppLink
from .test_signup_web import MSISDN, _LinkBase


def fancy(text, upper=0x1D670, lower=0x1D68A, digit=0x1D7F6):
    """`text` as a phone's monospace "font" keyboard types it."""
    return "".join(
        chr(upper + ord(c) - 65) if "A" <= c <= "Z" else
        chr(lower + ord(c) - 97) if "a" <= c <= "z" else
        chr(digit + ord(c) - 48) if "0" <= c <= "9" else c for c in text)


class PlainLettersTests(SimpleTestCase):

    def test_fancy_fonts_become_ordinary_letters(self):
        self.assertEqual(plain_letters(fancy("Send 5k to 0123456789")), "Send 5k to 0123456789")
        self.assertEqual(plain_letters(fancy("Balance", 0x1D400, 0x1D41A)), "Balance")
        self.assertEqual(plain_letters("Ｂａｌａｎｃｅ ５ｋ"), "Balance 5k")
        self.assertEqual(plain_letters("ⓑⓐⓛⓐⓝⓒⓔ"), "balance")
        self.assertEqual(plain_letters("ʙᴀʟᴀɴᴄᴇ"), "balance")

    def test_everything_else_is_left_alone(self):
        for text in ("Send ₦5,000 to Ada 👍", "Ẹ ṣé, mo fẹ́ rí owó mi", "Ina so in tura kuɗi",
                     "5²", "½", "ℹ️ ①", "", "مرحبا"):
            with self.subTest(text=text):
                self.assertEqual(plain_letters(text), text)


class NotAThumbsUpTests(SimpleTestCase):

    def test_only_real_courtesies_and_emoji_are_acknowledgements(self):
        for text in ("ok", "thanks", "👍", "🙏🙏", "done, thank you"):
            self.assertTrue(router._is_acknowledgement(text), text)
        for text in ("am waiting for you", "مرحبا", "сколько", fancy("how much")):
            self.assertFalse(router._is_acknowledgement(text), text)


class SafeReasonTests(SimpleTestCase):

    def test_the_app_is_never_mentioned(self):
        self.assertEqual(ai.safe_reason(
            "I can't do that here. Please try reloading the page or opening the Zitch app. "
            "What would you like to do?"), "I can't do that here. What would you like to do?")
        self.assertEqual(ai.safe_reason("I can't close an account here — please use the Zitch app."),
                         "I can't close an account here")
        self.assertEqual(ai.safe_reason("Use the mobile app for that."), "")

    def test_whatsapp_is_not_the_app(self):
        text = "You can do this here on WhatsApp. How much?"
        self.assertEqual(ai.safe_reason(text), text)

    def test_the_instructions_no_longer_point_to_the_app(self):
        self.assertNotIn("point them to the Zitch app", ai.SYSTEM_PROMPT)


class PictureTests(SimpleTestCase):

    def read(self, described, caption=""):
        with patch("whatsapp.llm.configured", return_value=True), \
             patch("whatsapp.providers.download_media", return_value=(b"jpg", "image/jpeg")), \
             patch("utility.qr.decode_image", return_value=""), \
             patch("whatsapp.llm.describe_image", return_value=described):
            return media.interpret("image", "m1", caption)[0]

    def test_a_picture_that_is_no_payment_says_it_is_a_picture(self):
        for first in ("PAYMENT: none", "PAYMENT: type=other account=none bank=none amount=none"):
            said = self.read(first + "\nA page that says it can't be reached.")
            self.assertTrue(media.is_plain_picture(said), said)
            self.assertIn("can't be reached", said)

    def test_a_payment_or_a_captioned_picture_is_not_marked(self):
        self.assertFalse(media.is_plain_picture(
            self.read("PAYMENT: account=9727326728 bank=Opay amount=2800\nA slip.")))
        self.assertFalse(media.is_plain_picture(self.read("PAYMENT: none\nA cat.", "my balance")))


class _Chat(_LinkBase):

    def setUp(self):
        super().setUp()
        SystemSetting.set("ai_enabled_global", "1")
        WhatsAppLink.objects.filter(user=self.user).update(ai_enabled=True)
        patcher = patch("whatsapp.ai.llm_available", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ready(self):
        self.user.transaction_pin = make_password("482915")
        self.user.save(update_fields=["transaction_pin"])

    def say(self, text, name="clarify", **given):
        answer = {"name": name, "input": given}
        with patch("whatsapp.llm.call_tools", return_value=answer) as model:
            router.handle_inbound(MSISDN, text)
        self.model = model
        return self.last()

    def last(self):
        return self.reply.call_args.args[1] if self.reply.call_args else ""

    def told(self):
        return self.model.call_args.args[1]


class FancyFontChatTests(_Chat):

    def test_a_fancy_keyword_is_the_keyword(self):
        self.ready()
        with patch.object(router, "send_menu") as menu:
            router.handle_inbound(MSISDN, fancy("Menu"))
        menu.assert_called_once()

    def test_a_fancy_sentence_reaches_the_model_in_ordinary_letters(self):
        self.ready()
        out = self.say(fancy("Am waiting for you"), reason="What would you like to do?")
        self.assertIn("Am waiting for you", self.told())
        self.assertIn("What would you like to do?", out)
        self.assertNotIn("whenever you need anything", out)


class ArrivesFromWhatsAppTests(_Chat):

    def logged(self, mid, body):
        from .views import _process

        _process({"id": mid, "from": MSISDN, "type": "text", "text": {"body": body}})
        return WaMessageLog.objects.get(msisdn=MSISDN, direction=WaMessageLog.IN,
                                        wa_message_id=mid).text

    def test_the_log_and_its_masking_read_fancy_letters(self):
        self.assertEqual(self.logged("m-1", fancy("How much this balance")), "How much this balance")
        self.assertEqual(self.logged("m-2", fancy("482915")), "[PIN]")
        self.assertNotIn("4829", self.logged("m-3", fancy("my pin is 4829")))


class SignupHelpTests(_Chat):

    def test_a_page_problem_gets_the_continue_button(self):
        before = self.cta.call_count
        self.say("the page is not opening", name="continue_signup")
        self.assertEqual(self.cta.call_count, before + 1)
        self.assertEqual(self.cta.call_args.kwargs["cta"], "Continue")
        self.assertNotIn("app", self.cta.call_args.args[1].lower().split())

    def test_a_picture_during_sign_up_gets_the_button_without_the_model(self):
        before = self.cta.call_count
        self.say(media.PLAIN_PICTURE.format("A browser page that can't be reached."))
        self.model.assert_not_called()
        self.assertEqual(self.cta.call_count, before + 1)

    def test_a_statement_during_sign_up_ends_with_the_button_not_the_menu(self):
        before = self.cta.call_count
        self.say("tell me a joke", reason="I can only help with your Zitch account.")
        self.assertEqual(self.cta.call_count, before + 1)
        self.assertIn("I can only help with your Zitch account.", self.cta.call_args.args[1])

    def test_someone_already_set_up_is_told_so(self):
        self.ready()
        before = self.cta.call_count
        # "the page is not opening" no longer reaches the model (test_fresh_link).
        out = self.say("I want to continue my registration", name="continue_signup")
        self.assertEqual(self.cta.call_count, before)
        self.assertIn("already set up", out)


class WhatTheModelIsToldTests(_Chat):

    def heard(self, text, minutes=2, intent=True):
        row = WaMessageLog.objects.create(
            msisdn=MSISDN, direction=WaMessageLog.IN, text=text,
            intent_json={"name": "clarify"} if intent else {})
        WaMessageLog.objects.filter(pk=row.pk).update(
            created=timezone.now() - timedelta(minutes=minutes))

    def test_where_the_customer_is(self):
        self.say("my uncle will explain it", reason="What do you need?")
        self.assertIn("not finished signing up", self.told())
        self.ready()
        self.say("my uncle will explain it", reason="What do you need?")
        self.assertNotIn("not finished signing up", self.told())

    def test_what_next_while_signing_up_needs_no_model(self):
        before = self.cta.call_count
        self.say("what next")
        self.model.assert_not_called()
        self.assertEqual(self.cta.call_count, before + 1)

    def test_recent_messages_come_without_figures(self):
        self.ready()
        self.heard("send 5000 to ada@example.test 0123456789")
        self.heard("yesterday's message", minutes=600)
        self.heard("never read by the model", intent=False)
        self.say("am waiting", reason="What do you need?")
        told = self.told()
        self.assertIn("send #", told)
        for private in ("5000", "0123456789", "example.test", "yesterday", "never read"):
            self.assertNotIn(private, told)

    def test_an_amount_now_is_kept_when_an_earlier_message_named_a_pin(self):
        self.ready()
        self.heard("i forgot my pin")
        self.say("abeg help me with 5000 matter", reason="What do you need?")
        self.assertIn("5000", self.told())

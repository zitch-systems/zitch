"""The how-to video goes to everyone who writes to Zitch, once per number, right
after their message is answered: no account, number or PIN needed."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from wallet.models import CustomerNotice, TransactionAlertDelivery
from wallet.notices import notice_unavailable, queue_notice
from wallet.test_welcome_video import WHATSAPP, FakeGraph
from wallet.tests import make_user
from whatsapp.how_to_video import send_due
from whatsapp.models import ConversationState, HowToVideo, WaMessageLog, WhatsAppLink

NEW = "2348030000881"


@override_settings(WHATSAPP=WHATSAPP)
class HowToVideoTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.graph = FakeGraph()
        self.enterContext(patch("whatsapp.providers._graph", return_value=self.graph))

    def writes(self, msisdn=NEW, text="hi", answered=True, ago=timedelta(0)):
        now = timezone.now()
        row = WaMessageLog.objects.create(msisdn=msisdn, direction=WaMessageLog.IN, text=text,
                                          processed_at=now if answered else None)
        WaMessageLog.objects.filter(pk=row.pk).update(created=now - ago)

    def joined(self, msisdn=NEW, **fields):
        user, _ = make_user("0" + msisdn[3:], f"{msisdn}@zitch.app")
        type(user).objects.filter(pk=user.pk).update(**fields) if fields else None
        WhatsAppLink.objects.create(user=user, wa_msisdn=msisdn, status=WhatsAppLink.ACTIVE)
        return user

    def got(self):
        return [m["to"] for m in self.graph.videos]

    def test_someone_with_no_account_gets_it_after_their_first_message(self):
        self.writes()
        self.assertEqual(send_due(), 1)
        self.assertEqual(self.got(), [NEW])

    def test_a_customer_with_no_account_number_or_pin_gets_it(self):
        self.joined(transaction_pin="")
        self.writes()
        send_due()
        self.assertEqual(self.got(), [NEW])

    def test_it_is_sent_once_however_much_they_write(self):
        for _ in range(3):
            self.writes()
            send_due()
        self.assertEqual(self.got(), [NEW])

    def test_it_waits_for_the_reply_to_go_first(self):
        self.writes(answered=False)
        self.assertEqual(send_due(), 0)
        WaMessageLog.objects.update(processed_at=timezone.now())
        self.assertEqual(send_due(), 1)

    def test_a_message_that_was_never_answered_does_not_hold_it_for_long(self):
        self.writes(answered=False, ago=timedelta(minutes=2))
        self.assertEqual(send_due(), 1)

    def test_someone_who_wrote_more_than_a_day_ago_is_not_tried(self):
        """WhatsApp refuses it until they write again."""
        self.writes(ago=timedelta(hours=24, minutes=1))
        self.assertEqual(send_due(), 0)

    def test_a_customer_already_owed_or_sent_the_first_one_gets_no_second(self):
        queue_notice(self.joined(), CustomerNotice.WELCOME_VIDEO, "how-to")
        self.writes()
        self.assertEqual(send_due(), 0)

    def test_a_suspended_customer_does_not_get_it(self):
        self.joined(is_active=False)
        self.writes()
        self.assertEqual(send_due(), 0)

    def test_someone_who_says_stop_does_not_get_it(self):
        self.writes(text="STOP")
        self.assertEqual(send_due(), 0)

    def test_someone_who_said_stop_before_does_not_get_it_when_they_write_again(self):
        for word in ("STOP", " Stop. ", "unsubscribe", "stop promotions"):
            with self.subTest(word=word):
                WaMessageLog.objects.all().delete()
                self.writes(text=word, ago=timedelta(days=20))
                self.writes(text="hi")
                self.assertEqual(send_due(), 0)
        self.assertEqual(self.got(), [])

    def test_a_sentence_with_stop_in_it_is_not_an_opt_out(self):
        self.writes(text="stop my card", ago=timedelta(hours=1))
        self.writes(text="hi")
        self.assertEqual(send_due(), 1)

    def test_an_existing_customer_who_said_stop_is_not_owed_it(self):
        queue_notice(self.joined(), CustomerNotice.WELCOME_VIDEO, "how-to")
        row = TransactionAlertDelivery.objects.get(notice__kind=CustomerNotice.WELCOME_VIDEO)
        self.writes()
        self.assertEqual(notice_unavailable(row), "")
        self.writes(text="Stop", ago=timedelta(days=3))
        self.assertEqual(notice_unavailable(row), "no_longer_owed")

    def test_it_does_not_interrupt_a_person_from_support(self):
        self.writes()
        ConversationState.objects.create(msisdn=NEW, status=ConversationState.HUMAN)
        self.assertEqual(send_due(), 0)

    def test_a_refused_video_is_tried_again_later_and_only_three_times(self):
        self.writes()
        self.graph.refuse = 131053
        send_due()
        self.assertEqual(send_due(), 0)      # not at once
        for _ in range(4):
            HowToVideo.objects.exclude(next_attempt_at=None).update(next_attempt_at=timezone.now())
            send_due()
        self.assertEqual(len(self.graph.videos), 3)

    def test_a_send_with_no_clear_answer_is_never_repeated(self):
        import requests

        self.writes()
        with patch("wallet.notices.send_how_to_video", side_effect=requests.Timeout):
            send_due()
        self.assertEqual(send_due(), 0)

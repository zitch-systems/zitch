"""Staff ask a customer to take the Tier 2 check again, with a fresh link."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from wallet.services import get_or_create_wallet
from whatsapp.models import AuditLog, PendingAction, WaMessageLog, WhatsAppLink
from whatsapp.verification_web import ACTION_TYPE, PIN

from .tests import PortalTestCase

User = get_user_model()
MSISDN = "2348011112233"
SENT = {"success": True}


@override_settings(ZITCH_LINKS={"API_BASE": "https://testserver"}, RATELIMIT_ENABLE=False)
class Tier2RetryTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        staff = User(username="ops@zitch.test", email="ops@zitch.test", is_staff=True, is_superuser=True)
        staff.set_password("Passw0rd123")
        staff.save()
        self.token = self.post("login", {"identifier": staff.email, "password": "Passw0rd123"}).json()["token"]
        self.user = User.objects.create(username="t2", first_name="Ada", phone="08011112233",
                                        phone_verified=True, bvn_verified=True, tier=1,
                                        tier2_review="pending", tier2_review_at=timezone.now())
        self.user.set_bvn("22222222222")
        self.user.save()
        wallet = get_or_create_wallet(self.user)
        wallet.account_number = "1234567890"
        wallet.save()
        self.link = WhatsAppLink.objects.create(user=self.user, wa_msisdn=MSISDN,
                                                status=WhatsAppLink.ACTIVE, linked_at=timezone.now())
        self.enterContext(patch("wallet.views.tier2_face_available", return_value=True))
        self.bank = self.enterContext(patch("wallet.views.ask_tier2_again", return_value=False))
        self.cta = self.enterContext(patch("whatsapp.providers.send_cta_url", return_value=SENT))
        self.template = self.enterContext(patch("wallet.alerts.send_alert_template", return_value=SENT))

    def wrote(self, text="hi"):
        WaMessageLog.objects.create(msisdn=MSISDN, direction=WaMessageLog.IN, text=text)

    def ask(self, token=None):
        return self.post("user-action", {"user_id": self.user.id, "action": "tier2_retry"},
                         token=token or self.token)

    def links(self):
        return PendingAction.objects.filter(user=self.user, action_type=ACTION_TYPE, state=PIN)

    def test_the_customer_gets_the_message_and_a_working_link(self):
        self.wrote()
        res = self.ask()
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIn("link sent", res.json()["message"])
        (msisdn, body, url), options = self.cta.call_args
        self.assertEqual(msisdn, MSISDN)
        self.assertIn("Tier 2 verification failed", body)
        self.assertIn("try again", body)
        self.assertTrue(url.startswith("https://testserver/wa/face/"))
        self.assertEqual(options["cta"], "Verify face")
        self.assertIs(options["allow_text_fallback"], False)
        self.assertEqual(self.links().count(), 1)
        self.assertTrue(AuditLog.objects.filter(action="user.tier2_retry",
                                                target=f"user:{self.user.id}").exists())

    def test_a_second_tap_does_not_close_the_link_the_customer_is_on(self):
        self.wrote()
        self.ask()
        self.assertEqual(self.ask().status_code, 409)
        self.assertEqual(self.cta.call_count, 1)
        self.assertEqual(self.links().count(), 1)

    def test_a_customer_silent_for_a_day_gets_the_template(self):
        res = self.ask()
        self.assertEqual(res.status_code, 200)
        self.assertIn("without the link", res.json()["message"])
        self.assertIn("reply 8", self.template.call_args.args[1])
        self.cta.assert_not_called()
        self.assertFalse(self.links().exists())

    def test_a_message_whatsapp_refused_is_reported_and_can_be_sent_again(self):
        self.wrote()
        self.cta.return_value = {"success": False}
        self.assertEqual(self.ask().status_code, 409)
        self.assertFalse(self.links().exists())
        self.assertFalse(AuditLog.objects.filter(action="user.tier2_retry").exists())
        self.cta.return_value = SENT
        self.assertEqual(self.ask().status_code, 200)

    def test_a_check_the_bank_has_confirmed_is_not_asked_for_again(self):
        self.wrote()
        self.bank.side_effect = lambda user: User.objects.filter(pk=user.pk).update(face_verified=True)
        self.assertEqual(self.ask().status_code, 409)
        self.cta.assert_not_called()

    def test_who_is_never_messaged(self):
        self.wrote()
        for change in (lambda: self.wrote("stop"),
                       lambda: User.objects.filter(pk=self.user.pk).update(is_active=False),
                       lambda: self.link.delete()):
            WaMessageLog.objects.filter(text="stop").delete()
            change()
            self.assertEqual(self.ask().status_code, 409)
        self.cta.assert_not_called()
        self.template.assert_not_called()

    def test_staff_without_the_users_role_cannot(self):
        self.wrote()
        viewer = User(username="v@zitch.test", email="v@zitch.test", is_staff=True)
        viewer.set_password("Passw0rd123")
        viewer.save()
        token = self.post("login", {"identifier": viewer.email, "password": "Passw0rd123"}).json().get("token")
        self.assertIn(self.ask(token=token or "none").status_code, (401, 403))
        self.cta.assert_not_called()

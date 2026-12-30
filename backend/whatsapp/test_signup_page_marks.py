"""What a customer part way through the sign-up page is told, and what we keep about
where they stopped (30 Dec 2026: 60 of 101 sign-ups were left unfinished, and nothing
showed whether they had ever opened the page)."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone

from . import router, signup_web
from .models import PendingAction
from .signup_web import DONE
from .test_signup_reminder import _Base as _ReminderBase
from .test_signup_web import BVN, MSISDN, PREVIEW_UA, WEBVIEW_UA, _LinkBase

User = get_user_model()


class OnlyWhatsLeftTests(_LinkBase):

    def setUp(self):
        super().setUp()
        User.objects.filter(pk=self.user.pk).update(signup_pin="hash")
        self.verified(account=False)
        self.user.refresh_from_db()

    def told(self, text):
        self.cta.reset_mock()
        router.handle_inbound(MSISDN, text)
        self.cta.assert_called_once()
        return self.cta.call_args.args[1], self.cta.call_args.kwargs["header"]

    def test_the_link_says_the_bvn_is_done_and_names_the_rest(self):
        body, header = self.told("continue")
        self.assertEqual(body, "Your BVN is verified. What's left: your NIN, a quick face check "
                               "and your address.")
        self.assertEqual(header, "Finish signing up")

    def test_no_reply_asks_for_the_bvn_again(self):
        for text, first in (("account number", "Finish signing up to get your account number."),
                            ("send money", "Finish signing up to send money."),
                            ("what next", "Your BVN is verified.")):
            with self.subTest(text=text):
                body, header = self.told(text)
                self.assertTrue(body.startswith(first), body)
                self.assertIn("Your BVN is verified. What's left: your NIN, a quick face check and "
                              "your address. Tap Continue to finish.", body)
                self.assertNotIn("Verify your", body + header)

    def test_only_the_address_when_the_bank_has_the_nin_and_face(self):
        User.objects.filter(pk=self.user.pk).update(tier2_review="pending")
        self.assertEqual(self.told("continue")[0], "Your BVN is verified. What's left: your address.")

    def test_nothing_is_listed_when_only_continue_is_left(self):
        User.objects.filter(pk=self.user.pk).update(tier2_review="pending",
                                                    address="12 Allen Avenue, Ikeja, Lagos")
        self.assertEqual(self.told("continue")[0], "Your BVN is verified. Tap Continue to finish.")

    def test_a_bvn_not_verified_yet_keeps_the_usual_words(self):
        User.objects.filter(pk=self.user.pk).update(bvn_verified=False)
        body, header = self.told("continue")
        self.assertEqual((body, header), (signup_web.LINK_BODY_PIN, signup_web.LINK_HEADER))
        self.assertEqual(self.told("send money")[0], signup_web.NUDGE_TEXT["send"])

    def test_stuck_gets_the_button_without_an_apology_for_not_understanding(self):
        for verified in (True, False):
            User.objects.filter(pk=self.user.pk).update(bvn_verified=verified)
            with self.subTest(verified=verified):
                body, _ = self.told("I'm stuck")
                self.assertNotIn("didn't get that", body)
                self.assertIn("Tap Continue", body)

    def test_stuck_does_not_close_a_page_that_is_open(self):
        self.tap()
        self.told("I'm stuck")
        self.assertIn(self.path, self.cta.call_args.args[2])

    def test_a_pin_typed_in_the_chat(self):
        body, _ = self.told("482915")
        self.assertIn("Your PIN starts working once you finish signing up.", body)
        self.assertNotIn("verify", body)


class ReminderSaysWhatsLeftTests(_ReminderBase):

    def test_the_reminder_names_the_rest(self):
        self.verified()
        self.run_at(minutes=61)
        self.assertEqual(self.body(), "Your Zitch account is almost ready. What's left: your NIN, a "
                                      "quick face check and your address. Tap Continue to finish.")


class MarksTests(_LinkBase):

    def marks(self):
        p = self.action().payload
        return p.get("at"), p.get("problem")

    def opened(self):
        return self.action().payload.get("opened_at")

    def test_a_link_nobody_opened_says_so(self):
        self.assertEqual(self.opened(), 0)
        self.assertEqual(self.marks(), (None, None))

    def test_opening_is_kept_once_and_logged(self):
        with self.assertLogs("whatsapp", "INFO") as logs:
            self.tap()
        first = self.opened()
        self.assertAlmostEqual(first, timezone.now().timestamp(), delta=30)
        self.assertEqual(self.marks(), ("bvn", None))
        self.assertIn(f"wa_signup_link_opened user={self.user.pk}", "\n".join(logs.output))
        with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(minutes=5)):
            self.tap()
        self.assertEqual(self.opened(), first)

    def test_a_link_preview_is_not_a_visit(self):
        self.tap(agent=PREVIEW_UA)
        self.assertEqual(self.opened(), 0)

    def test_stopping_before_chrome_is_told_apart(self):
        self.tap(agent=WEBVIEW_UA)
        self.assertTrue(self.opened())
        self.assertEqual(self.marks(), ("handoff", None))
        self.tap()
        self.assertEqual(self.marks(), ("bvn", None))

    def test_the_step_moves_with_them(self):
        self.tap()
        self.post("bvn_start", bvn=BVN)
        self.assertEqual(self.marks(), ("bvn_code", None))
        self.post("bvn_code", code="123456")
        self.assertEqual(self.marks(), ("nin", None))
        self.post("face_open")
        self.assertEqual(self.marks(), ("face", None))
        self.post("status")
        self.assertEqual(self.marks(), ("face", None))
        User.objects.filter(pk=self.user.pk).update(tier2_review="pending")
        self.post("status")
        self.assertEqual(self.marks(), ("address", None))

    def test_the_last_problem_is_kept_until_the_step_is_passed(self):
        self.post("bvn_start", bvn=BVN)
        self.post("bvn_code", code="999999")
        self.assertEqual(self.marks(), ("bvn_code", "refused"))
        self.post("status")
        self.assertEqual(self.marks(), ("bvn_code", "refused"))
        self.post("bvn_code", code="123456")
        self.assertEqual(self.marks(), ("nin", None))

    def test_a_typing_mistake_is_not_a_problem(self):
        self.post("bvn_start", bvn="12")
        self.assertEqual(self.marks(), ("bvn", None))

    def test_what_kind_of_problem(self):
        from django.http import JsonResponse

        def bank(status, **body):
            return patch("wallet.views.start_wema_identity",
                         return_value=JsonResponse(body, status=status))

        with bank(502, code="bank_unavailable", message="Down"):
            self.post("bvn_start", bvn=BVN)
        self.assertEqual(self.marks(), ("bvn", "bank"))
        with bank(409, code="existing_customer", message="Exists"), \
                patch("whatsapp.router._page_existing_customer"):
            self.post("bvn_start", bvn=BVN)
        self.assertEqual(self.marks(), ("bvn", "existing"))
        with patch.dict(signup_web.LIMITS, bvn_starts=0):
            self.post("bvn_start", bvn=BVN)
        self.assertEqual(self.marks(), ("bvn", "limit"))

    def test_a_visit_after_the_link_closed(self):
        PendingAction.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.tap().status_code, 410)
        self.assertTrue(self.opened())
        self.assertEqual(self.marks(), (None, "closed"))

    def test_a_visit_to_a_replaced_link(self):
        old = self.action()
        signup_web.start(self.user, MSISDN)
        self.assertEqual(self.tap().status_code, 410)
        old.refresh_from_db()
        self.assertEqual(old.payload["problem"], "closed")
        self.assertEqual(self.opened(), 0)

    def test_someone_who_finished_is_left_alone(self):
        User.objects.update(transaction_pin="hash")
        PendingAction.objects.update(expires_at=timezone.now() - timedelta(days=1))
        self.tap()
        self.assertEqual((self.opened(), self.marks()), (0, (None, None)))

    def test_nothing_personal_is_logged_or_kept(self):
        with self.assertLogs("whatsapp", "INFO") as logs:
            self.post("bvn_start", bvn=BVN)
            self.post("bvn_code", code="999999")
        self.assertNotIn(BVN, "\n".join(logs.output) + str(self.action().payload))
        self.assertNotIn(MSISDN, "\n".join(line for line in logs.output if "wa_signup_link_" in line))

    def test_the_page_still_works_when_the_mark_cannot_be_kept(self):
        with patch("whatsapp.signup_web._save", side_effect=RuntimeError):
            self.assertEqual(self.tap().status_code, 200)

    def test_a_finished_sign_up_keeps_when_it_was_opened(self):
        self.tap()
        when = self.opened()
        User.objects.filter(pk=self.user.pk).update(
            signup_pin="hash", bvn_verified=True, tier2_review="pending")
        # The link is bound to the account's details as they were when it was sent.
        pa = self.action()
        pa.payload["credentials"] = signup_web._stamp(User.objects.get(pk=self.user.pk))
        pa.save(update_fields=["payload"])
        self.post("address", house="12", street="Allen Avenue", state="Lagos", lga="Ikeja")
        done = self.action()
        self.assertEqual((done.state, done.payload.get("opened_at")), (DONE, when))
        self.assertNotIn("at", done.payload)

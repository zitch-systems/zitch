"""The Sign-ups page, from invented customers."""
from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import AccessToken, User
from compliance.services import erase_user_data
from wallet.models import Transaction, Wallet
from whatsapp.login_flow import STATES as SIGN_IN_STEPS
from whatsapp.models import (PendingAction, SignupFormStart, SignupReminder, WaMessageLog,
                             WaOnboarding, WhatsAppLink)
from whatsapp.reply_facts import FORM_SENT_LINE
from whatsapp.signup_web import LINK_BODY_PIN, LINK_HEADER, TICKS_TEXT_PIN

from .tests import PortalTestCase, make_staff

NOW = datetime(2026, 12, 20, 12, tzinfo=tz.utc)


def number(i):
    return f"234803000{i:04d}"


class OnboardingTests(PortalTestCase):
    def setUp(self):
        super().setUp()
        clock = patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.key = AccessToken.issue(make_staff("tunde", superuser=True), scope=AccessToken.ADMIN).key

    def msg(self, i, days=2, direction="in", text="hi", **extra):
        made = WaMessageLog.objects.create(msisdn=number(i), direction=direction, text=text, **extra)
        WaMessageLog.objects.filter(pk=made.pk).update(created=NOW - timedelta(days=days))

    def pending(self, i, step="flow_signup", **payload):
        WaOnboarding.objects.create(msisdn=number(i), step=step, payload=payload, expires_at=NOW)

    def person(self, i, account="", linked=True, wrote=True, **extra):
        extra = {"onboarded_via_whatsapp": True, **extra}
        user = User.objects.create(username=f"u{i}", phone=f"0803000{i:04d}",
                                   date_joined=NOW - timedelta(days=1), **extra)
        if account:
            Wallet.objects.update_or_create(user=user, defaults={"account_number": account})
        if linked:
            WhatsAppLink.objects.create(user=user, wa_msisdn=number(i), status=WhatsAppLink.ACTIVE)
        if wrote:
            self.msg(i)
        return user

    def read(self, status=200, **body):
        res = self.post("onboarding", body, token=self.key)
        self.assertEqual(res.status_code, status, res.content[:200])
        return res.json()

    def one_per_step(self):
        self.msg(1)
        self.msg(2)
        self.msg(2, direction="out", text=f"Tap *Create account* {FORM_SENT_LINE}.")
        self.msg(3)
        self.pending(3, first_name="Typedname")
        self.msg(4)
        self.pending(4, first_name="Typedname", phone_verified_flow=True)
        self.person(5, signup_pin="pin$hash", phone_verified=True)
        self.person(6, bvn_verified=True)
        self.person(7, account="0123456789")
        self.person(8, account="0123456780", transaction_pin="pbkdf2$secret",
                    address="12 Secret Street", tier2_review="pending",
                    first_name="Bola", last_name="Ade")
        done = self.person(9, account="0123456781", transaction_pin="x", tier=2, face_verified=True)
        Transaction.objects.create(user=done, reference="DEP1", amount=500, direction=Transaction.IN,
                                   service="Deposit", transaction_status=Transaction.SUCCESS)

    def test_each_step_is_read_from_real_rows(self):
        self.one_per_step()
        body = self.read()
        self.assertEqual(
            [(f["key"], f["count"], f["drop"]) for f in body["funnel"]],
            [("wrote", 9, 0), ("chose", 8, 1), ("details", 7, 1), ("phone", 6, 1), ("pin", 5, 1),
             ("opened", 4, 1), ("bvn", 4, 0), ("account", 3, 1), ("finished", 2, 1), ("address", 1, None),
             ("tier2_sent", 2, None), ("tier2", 1, None), ("deposit", 1, 1)])
        self.assertEqual(body["funnel"][1]["label"], "Chose Create account")
        self.assertEqual(body["funnel"][1]["pct"], 88.9)
        steps = {r["msisdn"]: (r["step"], r["state"], r["user"]) for r in body["rows"]}
        self.assertEqual(steps[number(1)], ("wrote", "stopped", None))
        self.assertEqual(steps[number(4)], ("phone", "stopped", None))
        self.assertEqual(steps[number(7)], ("account", "stopped", None))
        self.assertEqual(steps[number(8)], ("finished", "finished", "Bola Ade"))
        self.assertEqual(steps[number(9)][0], "deposit")
        row = next(r for r in body["rows"] if r["msisdn"] == number(7))
        self.assertEqual(row["missing"], ["NIN", "Face check", "Address"])
        self.assertEqual(row["kycSteps"][0]["step"], "BVN")

    def test_filters(self):
        self.one_per_step()
        self.msg(10, days=0)
        self.msg(11, days=60)
        self.assertEqual([r["msisdn"] for r in self.read(step="wrote")["rows"]],
                         [number(10), number(1)])
        self.assertEqual([r["msisdn"] for r in self.read(state="active")["rows"]], [number(10)])
        self.assertEqual(self.read(state="finished")["total"], 2)
        self.assertEqual([r["msisdn"] for r in self.read(q="bola")["rows"]], [number(8)])
        self.assertEqual(self.read(q="typedname")["total"], 0)
        self.assertEqual(self.read(q="08030000004")["total"], 1)
        self.assertEqual(self.read()["funnel"][0]["count"], 10)
        self.assertEqual(self.read(**{"from": "2026-10-01", "to": "2026-12-20"})["funnel"][0]["count"], 11)
        self.assertEqual(self.read(400, **{"from": "2026-09-01", "to": "2026-12-20"})["message"],
                         "Choose up to 92 days.")
        page = self.read(page=2, page_size=4)
        self.assertEqual((len(page["rows"]), page["total"], page["page"]), (4, 10, 2))

    def test_app_customers_and_sign_ins_are_not_counted(self):
        self.person(1, onboarded_via_whatsapp=False)
        self.person(2, onboarded_via_whatsapp=False, linked=False)
        self.msg(3)
        self.pending(3, step=SIGN_IN_STEPS[0])
        body = self.read()
        self.assertEqual((body["existing"], body["total"], body["funnel"][0]["count"]), (3, 0, 0))

    def test_alert_only_number_is_not_counted(self):
        self.msg(1, direction="out", text="Credit alert")
        self.msg(2, text="[reaction]")
        self.assertEqual(self.read()["funnel"][0]["count"], 0)

    def test_erased_customer_is_not_shown_as_an_unfinished_sign_up(self):
        self.msg(1)
        self.msg(1, direction="out", text=f"{LINK_HEADER}\n{TICKS_TEXT_PIN}\n\n{LINK_BODY_PIN}")
        self.msg(2, intent_json={"name": "check_balance"})
        self.msg(3, wa_message_id="flowexec-1", text="[flow] execute transfer")
        self.msg(3)
        body = self.read()
        self.assertEqual((body["unlinked"], body["total"], body["funnel"][0]["count"]), (3, 0, 0))

    def test_erase_user_data_takes_the_number_out_of_the_sign_ups(self):
        user = self.person(1, account="0123456789", transaction_pin="x")
        self.msg(1, direction="out", text=f"Tap *Create account* {FORM_SENT_LINE}.")
        erase_user_data(user)
        body = self.read()
        self.assertEqual((body["unlinked"], body["total"], body["funnel"][0]["count"]), (1, 0, 0))

    def test_numbers_that_said_stop_are_counted_but_not_listed(self):
        self.msg(1)
        self.msg(2)
        self.msg(2, text="Stop")
        body = self.read()
        self.assertEqual(body["funnel"][0]["count"], 2)
        self.assertEqual(([r["msisdn"] for r in body["rows"]], body["total"]), ([number(1)], 1))
        self.assertEqual(body["rows"][0]["stateLabel"], "Gone quiet")

    def test_a_start_date_after_today_is_refused(self):
        self.assertEqual(self.read(400, **{"from": "2027-01-01"})["message"],
                         "Choose a start date up to today.")

    def test_response_holds_no_bvn_nin_address_pin_hash_or_typed_name(self):
        self.one_per_step()
        User.objects.filter(username="u7").update(
            bvn_last4="9876", bvn_hash="bvnhashvalue", nin_last4="5432", nin_hash="ninhashvalue",
            first_name="Unfinished", email="unfinished@example.test")
        text = str(self.read())
        for secret in ("9876", "bvnhashvalue", "5432", "ninhashvalue", "Secret Street",
                       "pbkdf2$secret", "pin$hash", "Typedname", "Unfinished", "unfinished@"):
            self.assertNotIn(secret, text)

    def test_reminder_states(self):
        users = [self.person(i) for i in range(1, 6)]
        SignupReminder.objects.create(user=users[0], sent_at=NOW)
        SignupReminder.objects.create(user=users[1])
        SignupReminder.objects.create(user=users[2], next_attempt_at=NOW)
        rows = {r["msisdn"]: r for r in self.read()["rows"]}
        self.assertEqual([rows[number(i)]["reminder"]["label"] for i in range(1, 6)],
                         ["Sent", "Could not send", "Trying again", "Not sent", "Not sent"])
        self.assertEqual(rows[number(1)]["reminder"]["at"], NOW.isoformat())

    def test_a_number_without_an_account_shows_its_own_reminder(self):
        for i, sent in ((1, {"attempts": 1, "sent_at": NOW}), (2, {}),
                        (3, {"attempts": 3})):
            self.msg(i)
            self.pending(i)
            SignupFormStart.objects.create(msisdn=number(i), opened_at=NOW, **sent)
        rows = {r["msisdn"]: r["reminder"] for r in self.read()["rows"]}
        self.assertEqual([rows[number(i)]["label"] for i in (1, 2, 3)],
                         ["Sent", "Not sent", "Could not send"])
        self.assertEqual(rows[number(1)]["at"], NOW.isoformat())

    def link(self, user, minutes=0, **marks):
        made = PendingAction.objects.create(
            user=user, msisdn=number(1), action_type="signup_web", state="open", payload=marks,
            expires_at=NOW)
        PendingAction.objects.filter(pk=made.pk).update(created=NOW + timedelta(minutes=minutes))

    def test_whether_the_page_was_opened_and_where_they_stopped(self):
        at = int(NOW.timestamp())
        people = [self.person(i, signup_pin="pin$hash") for i in range(1, 6)]
        self.link(people[0], opened_at=0)
        self.link(people[1], opened_at=at, at="bvn_code", problem="refused")
        self.link(people[2], opened_at=at, at="nin")
        self.link(people[2], minutes=40, opened_at=0)               # a newer button, not tapped
        self.link(people[3], opened_at=at + 60, problem="closed")
        self.link(people[4])                                        # before visits were recorded
        body = self.read()
        rows = {r["msisdn"]: r["visit"] for r in body["rows"]}
        self.assertEqual(rows[number(1)], {"opened": None, "at": "", "problem": ""})
        self.assertEqual(rows[number(2)], {"opened": NOW.isoformat(), "at": "Bank's SMS code",
                                           "problem": "Not accepted"})
        self.assertEqual(rows[number(3)], {"opened": NOW.isoformat(), "at": "NIN", "problem": ""})
        self.assertEqual(rows[number(4)]["problem"], "Link had closed")
        self.assertIsNone(rows[number(5)])
        counts = {f["key"]: (f["count"], f["drop"]) for f in body["funnel"]}
        self.assertEqual((counts["pin"], counts["opened"], counts["bvn"]), ((5, 0), (3, 2), (0, 3)))
        self.assertEqual(body["not_recorded"], 1)
        self.assertEqual({r["msisdn"] for r in self.read(step="opened")["rows"]},
                         {number(2), number(3), number(4)})

    def test_a_finished_customer_shows_no_stop(self):
        user = self.person(1, account="0123456789", transaction_pin="x", signup_pin="")
        self.link(user, opened_at=int(NOW.timestamp()))
        self.assertIsNone(self.read()["rows"][0]["visit"])

    def test_every_mark_the_page_keeps_has_words(self):
        import inspect
        import re

        from portal.onboarding import AT, PROBLEMS
        from whatsapp import signup_web

        source = inspect.getsource(signup_web)
        kept = set(signup_web._BVN_AT.values()) | {"pin", "address"}
        kept |= set(re.findall(r'at="(\w+)"', source))
        self.assertEqual(kept | {"nin"}, set(AT))
        kinds = set(re.findall(r'problem="(\w+)"', source))
        kinds |= {signup_web._problem(*c) for c in ((503, None), (429, None), (409, None),
                                                    (503, "off"), (409, "wait"))}
        self.assertEqual(kinds, set(PROBLEMS))

    def test_constant_queries_for_many_customers(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.read()
            return len(queries)

        self.one_per_step()
        few = count()
        for i in range(20, 50):
            self.person(i, account=f"01234{i:05d}")
        self.assertEqual(count(), few)

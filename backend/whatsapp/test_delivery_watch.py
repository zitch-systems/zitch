"""Meta failing to deliver our WhatsApp messages: why it failed is logged, and the
operator is told by email — and by nothing else.

30 Dec 2026: Meta stopped delivering from the number for hours over the Business
account's payment method (131042). Only transaction alerts left a trace; the
ordinary replies were accepted by the send API and then dropped, and nobody was
told. These tests pin the log line and the email."""
from unittest import mock

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings

from utility import alerts as alerts_module
from whatsapp import delivery_watch, providers
from whatsapp.views import _apply_status

_RESEND = {"BASE_URL": "https://resend.invalid", "API_KEY": "re_test_key",
           "FROM_EMAIL": "Zitch <no-reply@example.test>"}
_MSISDN = "2348011111111"


class _Reply:
    """What the Graph API sends back, as far as `_message_result` reads it."""

    def __init__(self, status, error):
        self.status_code = status
        self.ok = status < 400
        self._data = {"error": error}
        self.content = b"{}"

    def json(self):
        return self._data


def _failed(code, mid="wamid.OUT-1", title="Business eligibility payment issue",
            details="There was an error related to your payment method."):
    return {"id": mid, "status": "failed", "recipient_id": _MSISDN,
            "errors": [{"code": code, "title": title, "message": title,
                        "error_data": {"details": details}}]}


@override_settings(OPS_ALERT_EMAILS=["ops@example.test"], RESEND=_RESEND,
                   OPS_ALERT_REPEAT_SECONDS=3600)
class DeliveryWatchTests(TestCase):
    def setUp(self):
        cache.clear()
        alerts_module._sent.clear()
        alerts_module._seen_locally.clear()
        alerts_module._dropped["capped"] = 0
        patcher = mock.patch("utility.providers.send_email",
                             return_value={"success": True, "raw": {"id": "x"}})
        self.send = patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = mock.patch("utility.alerts.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def emails(self):
        alerts_module._drain(timeout=5)
        return self.send.call_args_list

    # -- the email -------------------------------------------------------------------

    def test_a_payment_refusal_after_acceptance_emails_the_operator_once(self):
        for n in range(3):
            _apply_status(_failed(131042, mid=f"wamid.OUT-{n}"))
        calls = self.emails()
        self.assertEqual(len(calls), 1)
        to, subject, body = calls[0].args[:3]
        self.assertEqual(to, "ops@example.test")
        self.assertIn("WhatsApp", subject)
        self.assertIn("131042", body)
        self.assertIn("payment method", body.lower())
        self.assertIn("Meta accepted", body)

    def test_a_payment_refusal_at_send_time_emails_the_operator_once(self):
        reply = _Reply(400, {"code": 131042, "message": "Business eligibility payment issue",
                             "error_data": {"details": "payment method"}})
        for _ in range(3):
            providers._log_if_rejected(reply, _MSISDN)
        calls = self.emails()
        self.assertEqual(len(calls), 1)
        self.assertIn("131042", calls[0].args[2])
        self.assertIn("refused", calls[0].args[2])

    def test_it_is_an_email_and_nothing_else(self):
        with mock.patch("utility.alerts.alert") as page, \
                mock.patch("whatsapp.delivery_watch.log.error") as shout:
            _apply_status(_failed(131042))
        page.assert_not_called()      # alert() would also go to Sentry
        shout.assert_not_called()
        self.assertEqual(len(self.emails()), 1)

    def test_a_locked_account_and_an_expired_token_are_different_incidents(self):
        _apply_status(_failed(131031, title="Account locked"))
        _apply_status(_failed(190, title="Access token expired"))
        self.assertEqual(len(self.emails()), 2)

    def test_one_customers_problem_is_logged_and_not_emailed(self):
        for code in (131026, 131047, 131049, 131056, 131030):
            _apply_status(_failed(code, title="Undeliverable"))
        self.assertEqual(self.emails(), [])

    def test_a_run_of_unknown_failures_emails_once_when_it_reaches_five(self):
        for n in range(4):
            _apply_status(_failed(132000, mid=f"wamid.T-{n}", title="Template parameter mismatch"))
        self.assertEqual(self.emails(), [])
        for n in range(4, 9):
            _apply_status(_failed(132000, mid=f"wamid.T-{n}", title="Template parameter mismatch"))
        calls = self.emails()
        self.assertEqual(len(calls), 1)
        self.assertIn("132000", calls[0].args[2])

    def test_meta_being_unreachable_counts_as_failing(self):
        session = mock.Mock()
        session.post.side_effect = requests.ConnectionError("down")
        with mock.patch("whatsapp.providers._graph", return_value=session):
            for _ in range(5):
                providers._send_chat("https://graph.invalid/x", {}, {}, _MSISDN)
        calls = self.emails()
        self.assertEqual(len(calls), 1)
        self.assertIn("not reachable", calls[0].args[2])

    def test_a_server_error_from_meta_counts_as_failing(self):
        reply = _Reply(503, {})
        for _ in range(5):
            providers._log_if_rejected(reply, _MSISDN)
        self.assertEqual(len(self.emails()), 1)

    def test_a_burst_asks_the_alert_module_once_a_minute_not_once_each(self):
        with mock.patch("whatsapp.delivery_watch.email_operator") as ask:
            for n in range(20):
                _apply_status(_failed(131042, mid=f"wamid.OUT-{n}"))
        self.assertEqual(ask.call_count, 1)

    def test_a_different_incident_after_the_first_is_still_emailed(self):
        _apply_status(_failed(131042))
        for n in range(5):
            _apply_status(_failed(132000, mid=f"wamid.T-{n}", title="Template parameter mismatch"))
        self.assertEqual(len(self.emails()), 2)

    # -- the log ---------------------------------------------------------------------

    def test_the_log_line_names_the_code_and_metas_words_but_no_customer(self):
        with self.assertLogs("whatsapp", level="WARNING") as logs:
            _apply_status(_failed(131042))
        line = next(row for row in logs.output if "wa_delivery_failed" in row)
        self.assertIn("source=status", line)
        self.assertIn("code=131042", line)
        self.assertIn("Business eligibility payment issue", line)
        self.assertNotIn(_MSISDN, line)
        self.assertNotIn("wamid.OUT-1", line)

    def test_a_send_refusal_is_logged_with_its_code_too(self):
        reply = _Reply(400, {"code": 131031, "message": "Account has been locked"})
        with self.assertLogs("whatsapp", level="WARNING") as logs:
            providers._log_if_rejected(reply, _MSISDN)
        line = next(row for row in logs.output if "wa_delivery_failed" in row)
        self.assertIn("source=send", line)
        self.assertIn("code=131031", line)
        self.assertNotIn(_MSISDN, line)

    def test_a_long_number_in_metas_words_is_not_logged_or_emailed(self):
        _apply_status(_failed(131042, details=f"Recipient {_MSISDN} is blocked"))
        with self.assertLogs("whatsapp", level="WARNING") as logs:
            _apply_status(_failed(131047, details=f"Recipient {_MSISDN} is blocked"))
        self.assertNotIn(_MSISDN, " ".join(logs.output))
        for call in self.emails():
            self.assertNotIn(_MSISDN, call.args[2])

    # -- never in the way ----------------------------------------------------------------

    def test_a_dead_cache_does_not_break_the_callback_or_hide_a_payment_refusal(self):
        dead = mock.Mock(**{name: mock.Mock(side_effect=RuntimeError("redis down"))
                            for name in ("add", "incr", "set", "touch")})
        with mock.patch("whatsapp.delivery_watch.cache", dead), \
                mock.patch("common.ratelimit.cache", dead):
            _apply_status(_failed(132000))
            _apply_status(_failed(131042))
        self.assertEqual(len(self.emails()), 1)

    def test_a_failing_email_provider_never_reaches_the_callback(self):
        self.send.side_effect = RuntimeError("resend down")
        _apply_status(_failed(131042))
        self.emails()

    @override_settings(OPS_ALERT_EMAILS=[])
    def test_with_no_operator_address_nothing_is_sent_and_nothing_breaks(self):
        _apply_status(_failed(131042))
        self.assertEqual(self.emails(), [])

    def test_a_malformed_error_never_raises(self):
        for errors in (None, [], ["bad"], [{"code": ["x"]}], [{"code": None, "title": {"a": 1}}]):
            _apply_status({"id": "wamid.X", "status": "failed", "errors": errors})
        delivery_watch.record_failure("status", object(), object(), message=object())

    def test_delivered_and_read_receipts_are_not_failures(self):
        with self.assertNoLogs("whatsapp", level="WARNING"):
            for status in ("sent", "delivered", "read"):
                _apply_status({"id": "wamid.OUT-1", "status": status})
        self.assertEqual(self.emails(), [])

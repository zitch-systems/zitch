"""The worker rides out a database restart instead of exiting and crash-looping.

10 Dec 2026: Render's database maintenance took the database away for under two
minutes. The first OperationalError escaped the worker's loop, the worker exited,
and Render restarted it five times while customers' messages waited.
"""
import signal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import InterfaceError, OperationalError
from django.test import SimpleTestCase, override_settings

from whatsapp.management.commands.whatsapp_worker import DatabaseOutage

TARGET = "whatsapp.management.commands.whatsapp_worker"


class RecordedThread:
    def __init__(self, *, target, args=(), name, **kwargs):
        pass

    def start(self):
        pass

    def join(self, *, timeout):
        pass


@override_settings(WHATSAPP_WORKER_RECONCILE=False)
class WorkerDatabaseRestartTests(SimpleTestCase):
    def run_worker(self, outcomes):
        """Run the loop over ``outcomes`` (exceptions or results); stop after the last."""
        handlers = {}
        calls = []
        waits = []

        def register(signum, handler):
            handlers[signum] = handler

        def process(_batch, **_kw):
            outcome = outcomes[len(calls)]
            calls.append(outcome)
            if len(calls) == len(outcomes):
                handlers[signal.SIGTERM](signal.SIGTERM, None)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        real_wait = __import__("threading").Event.wait

        def wait(event, timeout=None):
            waits.append(timeout)
            return real_wait(event, 0)

        stderr = StringIO()
        with patch(TARGET + ".signal.signal", side_effect=register), \
             patch(TARGET + ".threading.Thread", RecordedThread), \
             patch(TARGET + ".threading.Event.wait", wait), \
             patch(TARGET + ".connections.close_all") as close_all, \
             patch(TARGET + ".process_once", side_effect=process), \
             patch("utility.alerts.alert") as alert:
            call_command("whatsapp_worker", stdout=StringIO(), stderr=stderr)
        return calls, waits, stderr.getvalue(), close_all, alert

    def test_a_database_restart_is_waited_out_and_work_resumes(self):
        down = OperationalError("the database system is shutting down")
        calls, waits, log, close_all, alert = self.run_worker(
            [down, InterfaceError("connection already closed"), down, (2, 1)])
        self.assertEqual(len(calls), 4)               # still running after three failures
        self.assertEqual(waits, [1.0, 2.0, 4.0])      # backing off, interruptible by SIGTERM
        self.assertGreaterEqual(close_all.call_count, 3)   # fresh connections each retry
        self.assertIn("whatsapp_worker_database_unavailable failures=1", log)
        self.assertIn("error=InterfaceError", log)
        self.assertIn("whatsapp_worker_database_recovered failures=3", log)
        self.assertNotIn("shutting down", log)        # the driver's text can name the host
        alert.assert_not_called()                     # a short restart is not an incident

    def test_other_errors_still_stop_the_worker(self):
        with self.assertRaises(ValueError):
            self.run_worker([ValueError("a bug, not an outage")])

    def test_one_shot_runs_report_the_failure(self):
        with patch(TARGET + ".process_once", side_effect=OperationalError("down")), \
             self.assertRaises(OperationalError):
            call_command("whatsapp_worker", "--once", stdout=StringIO())


class DatabaseOutageTests(SimpleTestCase):
    def setUp(self):
        self.now = 1000.0
        self.stderr = StringIO()
        self.outage = DatabaseOutage(self.stderr, clock=lambda: self.now)

    def test_backoff_doubles_to_thirty_seconds(self):
        with patch("utility.alerts.alert"), \
             patch("whatsapp.management.commands.whatsapp_worker.connections.close_all"):
            delays = [self.outage.failed(OperationalError("down")) for _ in range(8)]
        self.assertEqual(delays, [1, 2, 4, 8, 16, 30, 30, 30])

    def test_a_long_outage_is_emailed_once_and_rearms_after_recovery(self):
        with patch("utility.alerts.alert") as alert, \
             patch("whatsapp.management.commands.whatsapp_worker.connections.close_all"):
            self.outage.failed(OperationalError("down"))
            self.now += 299
            self.outage.failed(OperationalError("down"))
            alert.assert_not_called()
            self.now += 1
            self.outage.failed(OperationalError("down"))
            self.now += 60
            self.outage.failed(OperationalError("down"))
            self.assertEqual(alert.call_count, 1)
            self.assertEqual(alert.call_args.kwargs["minutes_down"], 5)
            self.assertEqual(alert.call_args.kwargs["level"], "error")

            self.outage.recovered()
            self.assertIn("whatsapp_worker_database_recovered failures=4 down_seconds=360",
                          self.stderr.getvalue())
            self.outage.failed(OperationalError("down"))
            self.now += 300
            self.outage.failed(OperationalError("down"))
            self.assertEqual(alert.call_count, 2)

    def test_recovered_without_an_outage_says_nothing(self):
        self.outage.recovered()
        self.assertEqual(self.stderr.getvalue(), "")

    def test_an_alert_failure_does_not_stop_the_retry(self):
        self.now = 0.0
        with patch("utility.alerts.alert", side_effect=RuntimeError("email down")), \
             patch("whatsapp.management.commands.whatsapp_worker.connections.close_all"):
            self.outage.failed(OperationalError("down"))
            self.now = 400.0
            self.assertEqual(self.outage.failed(OperationalError("down")), 2.0)

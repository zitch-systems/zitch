"""The API pre-deploy step waits for a database that is still starting (1 December 2026)."""
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connections
from django.test import SimpleTestCase


class WaitForDatabaseTests(SimpleTestCase):
    databases = {"default"}

    def test_a_database_that_comes_up_is_waited_for(self):
        out = StringIO()
        refused = OperationalError("Connection refused")
        with mock.patch.object(connections["default"], "ensure_connection",
                               side_effect=[refused, refused, None]) as connect, \
                mock.patch("utility.management.commands.wait_for_database.time.sleep") as sleep:
            call_command("wait_for_database", stdout=out)
        self.assertEqual(connect.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertIn("accepting connections", out.getvalue())

    def test_a_database_that_never_comes_up_fails_the_build_at_the_deadline(self):
        clock = iter(range(0, 1000, 30))
        with mock.patch.object(connections["default"], "ensure_connection",
                               side_effect=OperationalError("Connection refused")), \
                mock.patch("utility.management.commands.wait_for_database.time.sleep"), \
                mock.patch("utility.management.commands.wait_for_database.time.monotonic",
                           side_effect=lambda: next(clock)):
            with self.assertRaises(CommandError):
                call_command("wait_for_database", "--timeout", "60", stdout=StringIO())

    def test_out_of_range_arguments_are_refused(self):
        with self.assertRaises(CommandError):
            call_command("wait_for_database", "--timeout", "0", stdout=StringIO())

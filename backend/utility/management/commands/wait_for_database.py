"""Wait, with a deadline, until the database accepts connections.

The API's pre-deploy step (predeploy.sh) audits and migrates the shared
database, so it needs it up. When Render resumed every service after a billing
suspension on 1 December 2026, the API deploy reached PostgreSQL while it was
still refusing connections and failed ("Connection refused"); the other services,
which start with wait_for_migrations, rode the same restart out. This waits the
same way before the pre-deploy step touches it.
"""
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, InterfaceError, OperationalError, connections


class Command(BaseCommand):
    help = "Wait, with a deadline, until the database accepts connections."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS, choices=tuple(connections))
        parser.add_argument("--timeout", type=int, default=180,
                            help="Maximum wait in seconds (1–900; default 180).")
        parser.add_argument("--interval", type=int, default=5,
                            help="Seconds between attempts (1–60; default 5).")

    def handle(self, *args, **options):
        timeout, interval = options["timeout"], options["interval"]
        if not 1 <= timeout <= 900 or not 1 <= interval <= 60:
            raise CommandError("--timeout must be 1–900 and --interval must be 1–60 seconds.")
        connection = connections[options["database"]]
        original_options = connection.settings_dict["OPTIONS"]
        if connection.vendor == "postgresql":
            # A host that drops packets would otherwise hang the deploy past the
            # deadline; restored before exit, as wait_for_migrations does.
            connection.close()
            connection.settings_dict["OPTIONS"] = {**original_options, "connect_timeout": 5}
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    connection.ensure_connection()
                    self.stdout.write(self.style.SUCCESS("Database is accepting connections."))
                    return
                except (OperationalError, InterfaceError):
                    connection.close()
                    if time.monotonic() >= deadline:
                        raise CommandError(
                            f"Database still not accepting connections after {timeout}s.") from None
                    self.stdout.write("Database not accepting connections yet; retrying.")
                    time.sleep(interval)
        finally:
            connection.close()
            connection.settings_dict["OPTIONS"] = original_options

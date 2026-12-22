"""Provision staff operators for the ops/admin portal.

Operators are ``User(is_staff=True)`` accounts that log in at ``/api/ops/login/``
and ``/api/admin/login/`` with a password; their capabilities come from a Django
Group named after the role (finance / support / read_only) or from
``is_superuser`` (super_admin). Nothing else in the app creates these, so without
this command a fresh deploy has no way into the back office and the e2e harness
can't exercise its ops/admin sections.

Two modes:
  * Create one real operator (works anywhere). Prefer naming an environment
    variable that holds the password, so it never appears in argv:
        OPS_PASSWORD='...' python manage.py seed_ops --username ada --role finance \
            --password-env OPS_PASSWORD
    ``--password '...'`` still works for local use, but a command-line argument
    is visible to every other user and process on the host (``ps``,
    ``/proc/<pid>/cmdline``) and can land in shell history and deploy logs.
  * Seed the demo operator set used by e2e_smoke.py (dapo/funmi/...), with a
    password supplied through ZITCH_DEMO_OPERATOR_PASSWORD — blocked whenever
    DEBUG is off, so a production box never gets default-credential operators
    by accident:
        python manage.py seed_ops
"""
import os
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

User = get_user_model()

ROLES = ["finance", "support", "read_only", "super_admin"]
DEMO_PASSWORD = os.environ.get("ZITCH_DEMO_OPERATOR_PASSWORD", "")
# (username, role) — matches the operators e2e_smoke.py logs into across the ops
# (/api/ops/) and console admin (/api/admin/) sections.
DEMO_OPERATORS = [
    ("amara", "super_admin"),
    ("dapo", "finance"),
    ("funmi", "support"),
    ("ada", "read_only"),
]


class Command(BaseCommand):
    help = "Create staff operators (roles: finance / support / read_only / super_admin)."

    def add_arguments(self, parser):
        parser.add_argument("--username")
        parser.add_argument("--role", choices=ROLES)
        password = parser.add_mutually_exclusive_group()
        password.add_argument(
            "--password",
            help="Password as an argument. Local use only: argv is visible to other "
                 "processes on the host. Prefer --password-env.",
        )
        password.add_argument(
            "--password-env",
            metavar="VARIABLE",
            help="Name of an environment variable holding the password "
                 "(for example DJANGO_SUPERUSER_PASSWORD). Keeps it out of argv.",
        )
        parser.add_argument("--email")
        parser.add_argument(
            "--preserve-existing-password",
            action="store_true",
            help="Leave the named operator as it is if it already exists.",
        )

    @staticmethod
    def _password(opts):
        variable = opts.get("password_env")
        if not variable:
            return opts.get("password")
        if opts.get("password"):
            raise CommandError("Use either --password or --password-env, not both.")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
            raise CommandError("--password-env must name an environment variable.")
        value = os.environ.get(variable, "")
        if not value:
            # Name the variable, never its value.
            raise CommandError(f"Environment variable {variable} is unset or empty.")
        return value

    def handle(self, *args, **opts):
        if opts.get("username"):
            password = self._password(opts)
            if not password:
                raise CommandError(
                    "--password-env (or --password) is required when creating or "
                    "updating a named operator."
                )
            self._upsert(opts["username"], opts.get("role") or "read_only",
                         password,
                         opts.get("email") or f"{opts['username']}@zitch.ng",
                         preserve_existing_password=opts["preserve_existing_password"])
            return

        if not settings.DEBUG:
            raise CommandError(
                "Refusing to seed demo operators while DEBUG is off. "
                "Create a real operator with --username/--role/--password-env."
            )
        if not DEMO_PASSWORD:
            raise CommandError(
                "Set ZITCH_DEMO_OPERATOR_PASSWORD before seeding local demo operators."
            )
        for username, role in DEMO_OPERATORS:
            self._upsert(username, role, DEMO_PASSWORD, f"{username}@zitch.ng")
        self.stdout.write(self.style.SUCCESS(f"Seeded {len(DEMO_OPERATORS)} demo operators."))

    @transaction.atomic  # all or nothing: the next deploy leaves an operator that exists alone
    def _upsert(self, username, role, password, email, *, preserve_existing_password=False):
        # phone stays NULL. It used to be fabricated from `hash(username)`, which
        # was both non-deterministic (Python salts str hashes per process, so a
        # re-deploy invented a different number) and a real hazard: the value
        # looked like a Nigerian mobile and `phone` is unique, so colliding with
        # a customer's number raised IntegrityError inside the deploy script — which runs
        # under `set -o errexit`, failing the whole deploy and leaving the
        # previous release serving. Operators sign in by username or email, and
        # the column is nullable (Postgres permits many NULLs under UNIQUE).
        user, created = User.objects.get_or_create(
            username=username, defaults={"email": email, "phone": None},
        )
        if preserve_existing_password and not created:
            # An ordinary deploy. The owner may have switched this operator off
            # or lowered its role since; only the recovery reset puts it back.
            self.stdout.write(f"  kept operator '{username}' as it is")
            return
        user.is_staff = True
        user.is_active = True
        # Role updates replace privileges instead of accumulating them. Without
        # this, downgrading a super-admin left is_superuser=True and moving an
        # operator between groups kept the old role's capabilities.
        user.is_superuser = role == "super_admin"
        user.set_password(password)
        user.save()
        user.end_sessions()
        user.groups.clear()
        if role != "super_admin":
            group, _ = Group.objects.get_or_create(name=role)
            user.groups.add(group)
        self.stdout.write(f"  {'created' if created else 'updated'} operator '{username}' ({role})")

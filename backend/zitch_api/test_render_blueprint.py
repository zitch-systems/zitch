"""Static safety invariants for the shared Render Blueprint."""
import re
from pathlib import Path

from django.test import SimpleTestCase


BLUEPRINT = Path(__file__).resolve().parents[2] / "render.yaml"


class RenderBlueprintSafetyTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.text = BLUEPRINT.read_text(encoding="utf-8")

    def test_every_deployable_service_waits_for_repository_checks(self):
        self.assertNotIn("autoDeployTrigger: commit", self.text)
        # The API, the WhatsApp worker and the one scheduler cron.
        self.assertEqual(self.text.count("autoDeployTrigger: checksPass"), 3)

    def test_only_api_generates_secret_and_all_consumers_source_it(self):
        secret_blocks = re.findall(
            r"- key: DJANGO_SECRET_KEY\n(?P<config>\s+[^\n]+)", self.text,
        )
        self.assertEqual(len(secret_blocks), 3)
        self.assertEqual(sum("generateValue: true" in row for row in secret_blocks), 1)
        self.assertEqual(sum("fromService:" in row for row in secret_blocks), 2)

    def test_non_api_builds_wait_for_api_migrations_and_recheck_before_start(self):
        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            builds = re.findall(r'^    buildCommand: "([^"]+)"', text, re.MULTILINE)
            starts = re.findall(r'^    startCommand: "([^"]+)"', text, re.MULTILINE)
            self.assertEqual(builds.count("./build.sh"), 1, filename)
            self.assertEqual(builds.count(
                "pip install -r requirements.txt && python manage.py wait_for_migrations --timeout 600 --interval 5"
            ), 2, filename)
            # The worker may wait for the database first; it still rechecks
            # migrations before it starts.
            self.assertEqual(sum(command.replace(
                "python manage.py wait_for_database --timeout 300 --interval 5 && ", "", 1
            ).startswith("python manage.py migrate --check && ") for command in starts), 2, filename)
            self.assertNotRegex(text, r"manage.py migrate(?:[\"\n]| &&)")

    def test_api_migrates_in_pre_deploy_never_in_the_build(self):
        """The build runs while the previous release serves and before the deploy
        can still fail; schema changes belong to the pre-deploy step only."""
        backend = BLUEPRINT.parent / "backend"
        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            api = re.search(r"^    name: zitch-api-ry6y$.*?(?=^  - type:|\Z)", text, re.M | re.S).group(0)
            self.assertIn("    rootDir: backend\n", api, filename)
            self.assertIn('    buildCommand: "./build.sh"\n', api, filename)
            self.assertIn('    preDeployCommand: "./predeploy.sh"\n', api, filename)
            self.assertEqual(text.count("preDeployCommand:"), 1, filename)

        build = (backend / "build.sh").read_text(encoding="utf-8")
        commands = [line.strip() for line in build.splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(commands, ["set -o errexit", "pip install -r requirements.txt",
                                    "python manage.py collectstatic --no-input"])

        predeploy = (backend / "predeploy.sh").read_text(encoding="utf-8")
        self.assertTrue((backend / "predeploy.sh").stat().st_mode & 0o111, "predeploy.sh must be executable")
        self.assertIn("set -o errexit", predeploy)
        order = ["python manage.py wait_for_database", "python manage.py audit_card_uniqueness",
                 "python manage.py migrate --no-input", "python manage.py write_off_retired_funding",
                 "python manage.py deploy_whatsapp_flow", "python manage.py partnership_diagnostics",
                 "python manage.py reconciliation_evidence", "python manage.py seed_plans",
                 "python manage.py seed_wema_plans", "python manage.py seed_ops"]
        positions = [predeploy.index(step) for step in order]
        self.assertEqual(positions, sorted(positions))

    def test_the_worker_receives_the_deploy_signal_itself(self):
        # Behind the shell that runs `&&`, SIGTERM can reach the shell and not the
        # worker, which is then killed mid-send and drops the alerts it claimed.
        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            starts = [command for command in re.findall(r'^    startCommand: "([^"]+)"', text, re.MULTILINE)
                      if "whatsapp_worker" in command]
            self.assertEqual(len(starts), 1, filename)
            self.assertIn("&& exec python manage.py whatsapp_worker", starts[0], filename)

    def test_the_worker_waits_out_a_database_restart_before_starting(self):
        # 10 Dec 2026: during Render's database maintenance the worker failed
        # `migrate --check` on every restart and crash-looped until it was back.
        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            starts = [command for command in re.findall(r'^    startCommand: "([^"]+)"', text, re.MULTILINE)
                      if "whatsapp_worker" in command]
            self.assertTrue(starts[0].startswith(
                "python manage.py wait_for_database --timeout 300 --interval 5 && "
                "python manage.py migrate --check && exec "), filename)

    def test_only_the_credentialed_worker_owns_terminal_whatsapp_delivery(self):
        """Money crons leave WhatsApp alerts retryable without copying Meta secrets."""
        keys = (
            "TXN_ALERTS_WHATSAPP",
            "WHATSAPP_MODE",
            "WHATSAPP_BASE_URL",
            "WHATSAPP_TOKEN",
            "WHATSAPP_PHONE_NUMBER_ID",
            "WHATSAPP_VERIFY_TOKEN",
            "WHATSAPP_APP_SECRET",
            "WHATSAPP_BUSINESS_NUMBER",
            "WHATSAPP_TXN_ALERT_TEMPLATE",
            "WHATSAPP_TXN_ALERT_TEMPLATE_LANG",
        )
        worker = re.search(
            r"^    name: zitch-whatsapp-worker-ry6y$.*?(?=^  - type:|\Z)",
            self.text,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(worker)
        for key in keys:
            self.assertRegex(
                worker.group(0),
                rf"- key: {re.escape(key)}\n\s+fromService: "
                rf"\{{type: web, name: zitch-api-ry6y, envVarKey: {re.escape(key)}\}}",
                f"zitch-whatsapp-worker must source {key} from zitch-api-ry6y",
            )

        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            # The scheduler cron runs run_maturities and reconcile_wema, which write
            # alerts; the worker alone sends them.
            for service in ("zitch-reconcile-wema-ry6y",):
                match = re.search(
                    rf"^    name: {re.escape(service)}$.*?(?=^  - type:|\Z)",
                    text,
                    re.MULTILINE | re.DOTALL,
                )
                self.assertIsNotNone(match, service)
                block = match.group(0)
                self.assertRegex(
                    block, r"- key: TXN_ALERTS_WHATSAPP\n\s+fromService: "
                    r"\{type: web, name: zitch-api-ry6y, envVarKey: TXN_ALERTS_WHATSAPP\}",
                )
                for key in keys[1:] + ("WHATSAPP_QUEUE_KEY", "WHATSAPP_QUEUE_KEY_PREV"):
                    self.assertNotIn(f"- key: {key}", block,
                                     f"{service} must not carry WhatsApp credentials")

    def test_notification_writers_inherit_delivery_credentials_on_both_blueprints(self):
        for filename, suffix in (("render.yaml", "-ry6y"), ("render.frankfurt.yaml", "-ry6y")):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            for name in ("zitch-whatsapp-worker", "zitch-reconcile-wema"):
                block = re.search(rf"^    name: {name}{suffix}$.*?(?=^  - type:|\Z)",
                                  text, re.MULTILINE | re.DOTALL).group(0)
                for key in ("RESEND_API_KEY", "RESEND_FROM_EMAIL", "TERMII_API_KEY",
                            "TERMII_SENDER_ID", "TERMII_CHANNEL", "TERMII_BASE_URL",
                            "TXN_ALERTS_EMAIL", "TXN_ALERTS_SMS", "TXN_ALERTS_PUSH"):
                    self.assertIn(f"fromService: {{type: web, name: zitch-api{suffix}, envVarKey: {key}}}", block)
                if name == "zitch-reconcile-wema":
                    for key in ("WEMA_UPGRADE_KEY", "WEMA_UPGRADE_BASE_URL"):
                        self.assertIn(f"fromService: {{type: web, name: zitch-api{suffix}, envVarKey: {key}}}", block)

    def test_worker_inherits_shared_runtime_configuration_on_both_blueprints(self):
        """The API accepts/encrypts work that the worker later resumes.

        Independent dashboard copies of these values can make app and WhatsApp
        execute different bank/provider contracts or make queued messages
        undecryptable after a rotation.
        """
        keys = (
            "WEMA_CHANNEL_ID", "WEMA_WALLET_KEY", "WEMA_ACCOUNT_CREATION_KEY",
            "WEMA_BASE_URL", "WEMA_SIMULATION", "WEMA_CUTOVER_APPROVED", "WEMA_FACE_VERIFY_URL",
            "WEMA_FACE_CALLBACK_IPS", "WEMA_FACE_CB_MODE", "PREMBLY_BASE_URL",
            "PREMBLY_API_KEY", "PREMBLY_APP_ID", "WHATSAPP_QUEUE_KEY",
            "WHATSAPP_QUEUE_KEY_PREV", "SENTRY_DSN",
        )
        for filename, suffix in (("render.yaml", "-ry6y"), ("render.frankfurt.yaml", "-ry6y")):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            api_name = f"zitch-api{suffix}"
            worker = re.search(
                rf"^    name: zitch-whatsapp-worker{suffix}$.*?(?=^  - type:|\Z)",
                text, re.MULTILINE | re.DOTALL,
            )
            self.assertIsNotNone(worker)
            self.assertRegex(
                worker.group(0),
                r'- key: DJANGO_REQUIRE_SHARED_CACHE\n\s+value: "true"',
            )
            for key in keys:
                self.assertIn(
                    f"fromService: {{type: web, name: {api_name}, envVarKey: {key}}}",
                    worker.group(0),
                    f"{filename} worker must inherit {key}",
                )

    def test_queue_rotation_secret_is_dashboard_owned_on_both_blueprints(self):
        for filename, suffix in (("render.yaml", "-ry6y"), ("render.frankfurt.yaml", "-ry6y")):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            api = re.search(
                rf"^    name: zitch-api{suffix}$.*?(?=^  - type:|\Z)",
                text, re.MULTILINE | re.DOTALL,
            ).group(0)
            self.assertRegex(
                api,
                r"- key: WHATSAPP_QUEUE_KEY_PREV\n\s+sync: false",
            )
            self.assertNotRegex(
                api,
                r'- key: WHATSAPP_QUEUE_KEY_PREV\n\s+value: ""',
            )

    def test_scheduled_jobs_do_not_all_start_on_reconciliation_boundary(self):
        """One cron runs every periodic job (utility/schedule.py).

        reconcile_wema runs on every run and calls the bank. The daily scans keep
        their times off the hour and apart, as when they were separate crons, so
        no run starts three of them together.
        """
        from utility.schedule import JOBS

        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            schedules = re.findall(r'^    schedule: "([^"]+)"', text, re.MULTILINE)
            self.assertEqual(schedules, ["*/5 * * * *"], filename)
            self.assertIn('startCommand: "python manage.py migrate --check && '
                          'python manage.py run_schedule"', text, filename)
        times = [at for job in JOBS for at in job.at]
        self.assertNotIn(0, [minute for _hour, minute in times])
        self.assertEqual(len(times), len(set(times)))

    def test_every_service_that_emails_the_operator_has_its_fallback_address(self):
        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            services = re.findall(r"^  - type: .*?(?=^  - type: |^databases:|\Z)", text, re.M | re.S)
            for block in services:
                if "- key: OPS_ALERT_EMAILS" in block:
                    name = re.search(r"^    name: (.+)$", block, re.M).group(1)
                    self.assertIn("- key: DJANGO_SUPERUSER_EMAIL", block, f"{filename} {name}")

    def test_the_worker_follows_every_whatsapp_form_setting_on_the_api(self):
        """The worker picks the page a form opens on; the API answers that page.

        A switch set on one service and not the other sends customers to a page the
        other side does not expect, or (the sign-up link) leaves "send Continue for a
        new link" unanswered. Every WHATSAPP_FLOW setting is therefore set once, on
        the API, and the worker reads it from there.
        """
        settings_text = BLUEPRINT.parent.joinpath("backend", "zitch_api", "settings.py").read_text(
            encoding="utf-8")
        block = re.search(r"^WHATSAPP_FLOW = \{\n.*?^\}\n", settings_text, re.M | re.S).group(0)
        names = sorted(set(re.findall(r'os\.environ\.get\("(WHATSAPP_FLOW_[A-Z0-9_]+)"', block)))
        self.assertIn("WHATSAPP_FLOW_SIGNUP_LINK", names)
        self.assertGreaterEqual(len(names), 18)
        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            api = re.search(r"^    name: zitch-api-ry6y$.*?(?=^  - type:|\Z)", text, re.M | re.S).group(0)
            worker = re.search(r"^    name: zitch-whatsapp-worker-ry6y$.*?(?=^  - type:|\Z)",
                               text, re.M | re.S).group(0)
            for name in names:
                self.assertIn(f"- key: {name}\n        sync: false\n", api, f"{filename} {name}")
                self.assertIn(
                    f"- key: {name}\n        fromService: "
                    f"{{type: web, name: zitch-api-ry6y, envVarKey: {name}}}\n",
                    worker, f"{filename} {name}")

    def test_the_scheduler_cron_carries_what_every_job_needs(self):
        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            block = re.search(r"^    name: zitch-reconcile-wema-ry6y$.*?(?=^  - type:|\Z)",
                              text, re.MULTILINE | re.DOTALL).group(0)
            # purge_expired_sessions must cut off at the API's own token lifetimes.
            for key in ("TOKEN_TTL_HOURS", "ADMIN_TOKEN_TTL_HOURS", "REFRESH_ABSOLUTE_DAYS",
                        "OPS_ALERT_EMAILS", "KNOWN_BALANCE_DIFFERENCES", "SENTRY_DSN",
                        "WEMA_SOURCE_ACCOUNT"):
                self.assertIn(f"fromService: {{type: web, name: zitch-api-ry6y, envVarKey: {key}}}",
                              block, f"{filename} scheduler cron must inherit {key}")
            # The scheduler decides per run whether findings fail it.
            self.assertNotIn("WEMA_RECONCILE_FAIL_INCOMPLETE", block)

    def test_linked_bank_funding_ships_switched_off_on_both_blueprints(self):
        """DirectPay money is not in the customer's NUBAN; it must not credit the wallet."""
        for filename in ("render.yaml", "render.frankfurt.yaml"):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            api = re.search(r"^    name: zitch-api-ry6y$.*?(?=^  - type:|\Z)", text, re.M | re.S).group(0)
            self.assertIn('- key: BANKLINK_DIRECTPAY_FUNDING_ENABLED\n        value: "false"\n',
                          api, filename)
            self.assertEqual(text.count("- key: BANKLINK_DIRECTPAY_FUNDING_ENABLED"), 1, filename)

    def test_partnership_and_identity_configuration_cannot_diverge_between_consumers(self):
        """A worker must use the same active Partnership contract as the API."""
        keys = ("WEMA_PARTNERSHIP_MODE", "WEMA_BILLER_MODE", "WEMA_CUTOVER_APPROVED")
        flow_keys = ("WHATSAPP_FLOW_ID", "WHATSAPP_FLOW_PRIVATE_KEY", "WHATSAPP_FLOW_PRIVATE_KEY_PASSPHRASE")
        for filename, suffix in (("render.yaml", "-ry6y"), ("render.frankfurt.yaml", "-ry6y")):
            text = BLUEPRINT.with_name(filename).read_text(encoding="utf-8")
            self.assertNotIn("WEMA_VAS_", text.replace("WEMA_VAS_STATUS_LEGEND", "PARTNERSHIP_BILLER_LEGEND"))
            self.assertEqual(text.count("- key: WEMA_VAS_STATUS_LEGEND"), 3)
            self.assertNotIn("WHATSAPP_FLOW_VAS_", text)
            self.assertNotIn("WEMA_PARTNERSHIP_RESTORE_VAS", text)
            self.assertNotIn("- key: BANK_ACCOUNT_PROVIDER", text)
            self.assertNotIn("- key: KYC_PROVIDER", text)
            api_name = "zitch-api" + suffix
            services = re.findall(r"^  - type: .*?(?=^  - type: |^databases:|\Z)", text, re.M | re.S)
            for block in services:
                if "    runtime: python\n" not in block:
                    continue
                name = re.search(r"^    name: (.+)$", block, re.M).group(1)
                expected = keys + (flow_keys if "whatsapp-worker" in name or name == api_name else ())
                for key in expected:
                    if name == api_name:
                        self.assertIn(f"- key: {key}\n        sync: false", block)
                    else:
                        self.assertIn(f"fromService: {{type: web, name: {api_name}, envVarKey: {key}}}", block)

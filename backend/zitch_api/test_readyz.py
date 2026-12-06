"""Readiness is stricter than liveness and covers required shared state."""

from unittest.mock import patch

from django.test import Client, TestCase, override_settings


class ReadinessTests(TestCase):
    @override_settings(REQUIRE_SHARED_CACHE=True, PUBLIC_HEALTH_DETAILS=False)
    def test_production_readiness_discloses_no_component_topology(self):
        response = self.client.get("/readyz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": True})
        self.assertEqual(response["Cache-Control"], "no-store")

    @override_settings(REQUIRE_SHARED_CACHE=False)
    def test_database_only_deploy_is_ready(self):
        body = self.client.get("/readyz").json()
        self.assertEqual(body, {"status": True, "db": True, "cache": "not_required"})

    @override_settings(REQUIRE_SHARED_CACHE=True)
    def test_required_shared_cache_round_trips(self):
        response = self.client.get("/readyz")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["cache"])

    @override_settings(REQUIRE_SHARED_CACHE=True)
    @patch("zitch_api.urls._shared_cache_ready", return_value=False)
    def test_required_shared_cache_failure_is_not_ready(self, _cache):
        response = self.client.get("/readyz")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": False, "db": True, "cache": False})

    @override_settings(REQUIRE_SHARED_CACHE=True)
    @patch("zitch_api.urls._database_ready", return_value=False)
    def test_database_failure_short_circuits(self, _database):
        response = self.client.get("/readyz")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": False, "db": False, "cache": None})


class SchemaReadinessTests(TestCase):
    """Migrations run in the Render pre-deploy step. A release whose migrations
    are not applied (pre-deploy step missing or skipped) must not pass the
    health check, or Render would promote new code onto the old schema."""

    def setUp(self):
        patcher = patch("zitch_api.urls._SCHEMA_READY", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    @override_settings(REQUIRE_SHARED_CACHE=False, PUBLIC_HEALTH_DETAILS=True)
    def test_pending_migrations_are_not_ready(self):
        with patch("django.db.migrations.executor.MigrationExecutor.migration_plan",
                   return_value=[("pending", False)]):
            response = self.client.get("/readyz")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": False, "db": True, "cache": None,
                                           "migrations": "pending"})

    @override_settings(REQUIRE_SHARED_CACHE=False, PUBLIC_HEALTH_DETAILS=False)
    def test_pending_migrations_disclose_no_detail_in_production(self):
        with patch("django.db.migrations.executor.MigrationExecutor.migration_plan",
                   return_value=[("pending", False)]):
            response = self.client.get("/readyz")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": False})

    @override_settings(REQUIRE_SHARED_CACHE=False)
    def test_applied_schema_is_remembered_for_the_process(self):
        from django.db.migrations.executor import MigrationExecutor

        real_plan = MigrationExecutor.migration_plan
        with patch.object(MigrationExecutor, "migration_plan", autospec=True,
                          side_effect=real_plan) as plan:
            self.assertEqual(self.client.get("/readyz").status_code, 200)
            self.assertEqual(self.client.get("/readyz").status_code, 200)
        self.assertEqual(plan.call_count, 1)

    @override_settings(REQUIRE_SHARED_CACHE=False)
    def test_unreadable_migration_state_is_not_ready(self):
        with patch("django.db.migrations.executor.MigrationExecutor.__init__",
                   side_effect=RuntimeError("boom")):
            self.assertEqual(self.client.get("/readyz").status_code, 503)


class ProbesSkipHttpsRedirectTests(TestCase):
    """Render probes over plain HTTP and counts a 3xx as healthy, so a probe that
    is redirected to HTTPS passes without running any check at all."""

    @override_settings(SECURE_SSL_REDIRECT=True, REQUIRE_SHARED_CACHE=False)
    def test_readyz_answers_over_plain_http(self):
        response = Client().get("/readyz")
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["db"], True)

    @override_settings(SECURE_SSL_REDIRECT=True, REQUIRE_SHARED_CACHE=False)
    @patch("zitch_api.urls._database_ready", return_value=False)
    def test_readyz_failure_reaches_the_probe_over_plain_http(self, _database):
        self.assertEqual(Client().get("/readyz").status_code, 503)

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_healthz_answers_over_plain_http(self):
        self.assertEqual(Client().get("/healthz").status_code, 200)

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_other_paths_still_redirect(self):
        self.assertEqual(Client().get("/api/").status_code, 301)

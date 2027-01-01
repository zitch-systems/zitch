"""The web process is replaced every couple of thousand requests. That must never
cost a customer a payment reply.

On 31 December 2026 at 21:59:24 the process recycled five seconds into a transfer.
The job died with it, its claim stayed held for five minutes, and the receipt went
out at 22:04. Render's health checks alone reach the request limit, so it happened
about ten times a day. Each new process then loaded the AI library again on its
first AI message, which took several seconds on half a CPU.
"""
import importlib.util
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase

from whatsapp import jobs


def _conf():
    spec = importlib.util.spec_from_file_location(
        "gunicorn_conf_for_recycling", str(settings.BASE_DIR / "gunicorn.conf.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Job:
    """A dispatched message held open until the test lets it finish."""

    def __enter__(self):
        self.inside, self.release = threading.Event(), threading.Event()

        def held(pk):
            self.inside.set()
            self.release.wait(10)
            return "processed"

        self.patch = patch.object(jobs, "process_inbound_message", side_effect=held)
        self.patch.start()
        self.conns = patch.object(jobs.connections, "close_all")
        self.conns.start()
        slot = threading.Lock()
        slot.acquire()
        self.thread = threading.Thread(target=jobs._run_dispatched, args=(1, slot), daemon=True)
        self.thread.start()
        self.inside.wait(5)
        return self

    def finish(self):
        self.release.set()
        self.thread.join(5)

    def __exit__(self, *_exc):
        self.finish()
        self.patch.stop()
        self.conns.stop()


class RunningJobsTests(SimpleTestCase):
    def test_a_dispatched_message_counts_until_it_is_finished(self):
        before = jobs.jobs_running()
        with _Job() as job:
            self.assertEqual(jobs.jobs_running(), before + 1)
            job.finish()
            self.assertEqual(jobs.jobs_running(), before)

    def test_the_shared_drain_counts_too(self):
        seen = []
        jobs._DRAIN_LOCK.acquire()
        with patch.object(jobs, "process_inbound_batch",
                          side_effect=lambda batch: seen.append(jobs.jobs_running())), \
                patch("django.db.connections.close_all"):
            jobs._drain_worker(5)
        self.assertEqual(seen, [1])
        self.assertEqual(jobs.jobs_running(), 0)

    def test_waiting_ends_as_soon_as_the_job_does(self):
        with _Job() as job:
            threading.Timer(0.1, job.release.set).start()
            self.assertTrue(jobs.wait_until_idle(5))

    def test_waiting_gives_up_at_its_limit(self):
        with _Job():
            self.assertFalse(jobs.wait_until_idle(0.05))


class RecycleTests(SimpleTestCase):
    def _worker(self, nr, limit=2000):
        return SimpleNamespace(nr=nr, max_requests=limit)

    def test_a_process_near_its_limit_is_kept_while_a_message_is_being_answered(self):
        worker = self._worker(1999)
        with _Job():
            _conf().pre_request(worker, None)
        # Gunicorn adds one after this hook and recycles at the limit. Every
        # request thread may be past the hook already, so leave room for them all.
        self.assertLess(worker.nr + 32, worker.max_requests)

    def test_it_recycles_as_usual_when_nothing_is_running(self):
        worker = self._worker(1999)
        _conf().pre_request(worker, None)
        self.assertEqual(worker.nr, 1999)

    def test_the_count_is_left_alone_far_from_the_limit(self):
        worker = self._worker(100)
        with _Job():
            _conf().pre_request(worker, None)
        self.assertEqual(worker.nr, 100)

    def test_an_exiting_process_waits_for_the_message_it_is_answering(self):
        # A deploy stops the process whatever its request count says.
        with patch.object(jobs, "wait_until_idle", return_value=True) as wait:
            _conf().worker_exit(None, self._worker(5))
        seconds = wait.call_args.args[0]
        self.assertGreaterEqual(seconds, 15)
        self.assertLess(seconds, _conf().graceful_timeout)

    def test_hooks_do_nothing_before_the_app_is_loaded(self):
        with patch.dict(sys.modules):
            sys.modules.pop("whatsapp.jobs", None)
            worker = self._worker(1999)
            _conf().pre_request(worker, None)
            _conf().worker_exit(None, worker)
            self.assertNotIn("whatsapp.jobs", sys.modules)
        self.assertEqual(worker.nr, 1999)


class HealthCheckAndMemoryTests(SimpleTestCase):
    """Render asks /readyz every five seconds. Counted as traffic, that alone
    recycled an idle service ten times a day, each time unable to answer anyone for
    over four seconds. Memory, the reason to recycle at all, is now measured."""

    def _after(self, path, *, nr=500, megabytes=150, limit=2000):
        conf = _conf()
        worker = SimpleNamespace(nr=nr, max_requests=limit)
        with patch.object(conf, "_memory_mb", return_value=megabytes):
            conf.pre_request(worker, SimpleNamespace(path=path))
        return worker.nr + 1            # what gunicorn compares with the limit

    def test_a_health_check_does_not_bring_the_recycle_nearer(self):
        for path in ("/readyz", "/healthz"):
            with self.subTest(path=path):
                self.assertEqual(self._after(path), 500)

    def test_a_real_request_still_does(self):
        self.assertEqual(self._after("/webhooks/whatsapp"), 501)

    def test_a_process_holding_too_much_memory_is_recycled_now(self):
        self.assertGreaterEqual(self._after("/readyz", megabytes=400), 2000)

    def test_but_not_while_a_message_is_being_answered(self):
        with _Job():
            self.assertLess(self._after("/readyz", megabytes=400), 2000)

    def test_a_new_process_that_starts_large_is_not_recycled_over_and_over(self):
        self.assertLess(self._after("/readyz", nr=3, megabytes=400), 2000)

    def test_the_memory_reading_is_real(self):
        self.assertGreater(_conf()._memory_mb(), 20)


class LoadedOnceTests(SimpleTestCase):
    def _start(self, loader):
        conf = _conf()
        server = SimpleNamespace(log=SimpleNamespace(
            access_log=SimpleNamespace(addFilter=lambda _f: None),
            warning=lambda *_a: None))
        with patch.object(conf.importlib, "import_module", side_effect=loader) as load:
            conf.on_starting(server)
        return [c.args[0] for c in load.call_args_list]

    def test_the_slow_libraries_load_before_any_process_is_forked(self):
        self.assertIn("anthropic", self._start(lambda _name: None))

    def test_a_library_that_will_not_load_never_stops_the_server(self):
        def broken(_name):
            raise ImportError("not installed")

        self._start(broken)

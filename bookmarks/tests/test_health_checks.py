import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from huey.contrib.djhuey import HUEY as huey

from bookmarks.models import Bookmark, BookmarkHealthCheck
from bookmarks.services import health_checks, tasks
from bookmarks.services.http_client import get_allowlist
from bookmarks.tests.helpers import BookmarkFactoryMixin

# Loopback is blocked by the SSRF guard by default. The fake test server runs
# on loopback, so tests that expect to reach it allow localhost explicitly.
ALLOW_LOCALHOST = override_settings(LD_ALLOWED_INTERNAL_HOSTS="localhost,127.0.0.1")


class FakeHealthCheckServer:
    """
    Local HTTP server that fakes the responses a health check can encounter:
    200, 404, 429, 503, a redirect to a private address, and a route that never
    responds to trigger a read timeout. Counts the number of requests per path
    so tests can assert that targets are not hit more than once.
    """

    def __init__(self):
        self.request_counts = {}
        self.lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _record(self):
                with server.lock:
                    server.request_counts[self.path] = (
                        server.request_counts.get(self.path, 0) + 1
                    )

            def do_GET(self):
                self._record()
                if self.path == "/ok":
                    body = b"<html>ok</html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/missing":
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/rate-limited":
                    self.send_response(429)
                    self.send_header("Retry-After", "60")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/unavailable":
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/redirect-private":
                    # Redirect to loopback, which is a private/non-public
                    # address and must be refused by the SSRF guard
                    target = f"http://127.0.0.1:{server.port}/private-target"
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/slow":
                    # Hold the connection open without responding until the
                    # client gives up. The handler thread is daemonized.
                    time.sleep(30)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return f"http://localhost:{self.port}{path}"

    def count(self, path: str) -> int:
        with self.lock:
            return self.request_counts.get(path, 0)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class UnconnectableServer:
    """
    Opens and immediately closes a listening socket to reserve a free port,
    so connecting to it fails fast with a connection refused error.
    """

    def __init__(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.socket.close()

    @property
    def url(self) -> str:
        return f"http://localhost:{self.port}/"


class HealthCheckServerTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = FakeHealthCheckServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        get_allowlist.cache_clear()
        self.addCleanup(get_allowlist.cache_clear)
        # Request counts are cumulative at the server level, reset them so each
        # test only observes its own requests
        with self.server.lock:
            self.server.request_counts.clear()


class CheckUrlTestCase(HealthCheckServerTestCase):
    @ALLOW_LOCALHOST
    def test_successful_response_is_ok_with_single_request(self):
        outcome = health_checks.check_url(self.server.url("/ok"), timeout=5)

        self.assertEqual(BookmarkHealthCheck.STATUS_OK, outcome.status)
        self.assertEqual(200, outcome.http_status_code)
        self.assertIn("HTTP 200", outcome.detail)
        self.assertEqual(1, self.server.count("/ok"))

    @ALLOW_LOCALHOST
    def test_not_found_is_error_not_temporary(self):
        outcome = health_checks.check_url(self.server.url("/missing"), timeout=5)

        self.assertEqual(BookmarkHealthCheck.STATUS_ERROR, outcome.status)
        self.assertEqual(404, outcome.http_status_code)
        self.assertIn("HTTP 404", outcome.detail)
        self.assertEqual(1, self.server.count("/missing"))

    @ALLOW_LOCALHOST
    def test_429_is_temporary_not_dead(self):
        outcome = health_checks.check_url(self.server.url("/rate-limited"), timeout=5)

        self.assertEqual(BookmarkHealthCheck.STATUS_TEMPORARY, outcome.status)
        self.assertEqual(429, outcome.http_status_code)
        self.assertNotIn(BookmarkHealthCheck.STATUS_ERROR, outcome.status)

    @ALLOW_LOCALHOST
    def test_503_is_temporary_not_dead(self):
        outcome = health_checks.check_url(self.server.url("/unavailable"), timeout=5)

        self.assertEqual(BookmarkHealthCheck.STATUS_TEMPORARY, outcome.status)
        self.assertEqual(503, outcome.http_status_code)

    @ALLOW_LOCALHOST
    @override_settings(LD_HEALTH_CHECK_TIMEOUT=0.5)
    def test_read_timeout_is_unreachable_not_dead(self):
        outcome = health_checks.check_url(self.server.url("/slow"))

        self.assertEqual(BookmarkHealthCheck.STATUS_UNREACHABLE, outcome.status)
        self.assertIsNone(outcome.http_status_code)
        self.assertIn("0.5 seconds", outcome.detail)

    @ALLOW_LOCALHOST
    @override_settings(LD_HEALTH_CHECK_TIMEOUT=5)
    def test_connection_refused_is_unreachable(self):
        unconnectable = UnconnectableServer()
        outcome = health_checks.check_url(unconnectable.url)

        self.assertEqual(BookmarkHealthCheck.STATUS_UNREACHABLE, outcome.status)
        self.assertIn("Connection error", outcome.detail)

    def test_redirect_to_private_address_is_blocked(self):
        # The first hop (localhost) is allowed, but the redirect target is an
        # IP literal on the loopback range, which stays blocked. The SSRF guard
        # therefore refuses the redirect instead of following it.
        with override_settings(LD_ALLOWED_INTERNAL_HOSTS="localhost"):
            outcome = health_checks.check_url(
                self.server.url("/redirect-private"), timeout=5
            )

        self.assertEqual(BookmarkHealthCheck.STATUS_BLOCKED, outcome.status)
        self.assertIsNone(outcome.http_status_code)
        self.assertIn("security policy", outcome.detail)
        # The initial request reached the server, the private target did not
        self.assertEqual(1, self.server.count("/redirect-private"))
        self.assertEqual(0, self.server.count("/private-target"))

    def test_direct_loopback_url_is_blocked_without_allowlist(self):
        outcome = health_checks.check_url(self.server.url("/ok"), timeout=5)

        self.assertEqual(BookmarkHealthCheck.STATUS_BLOCKED, outcome.status)
        self.assertEqual(0, self.server.count("/ok"))

    def test_each_check_makes_exactly_one_request(self):
        with override_settings(LD_ALLOWED_INTERNAL_HOSTS="localhost,127.0.0.1"):
            for _ in range(3):
                health_checks.check_url(self.server.url("/ok"), timeout=5)

        self.assertEqual(3, self.server.count("/ok"))


class CheckBookmarkPersistenceTestCase(HealthCheckServerTestCase, BookmarkFactoryMixin):
    @ALLOW_LOCALHOST
    def test_check_bookmark_persists_result(self):
        bookmark = self.setup_bookmark(url=self.server.url("/ok"))

        health_check = health_checks.check_bookmark(bookmark)

        self.assertEqual(BookmarkHealthCheck.STATUS_OK, health_check.status)
        self.assertEqual(bookmark.id, health_check.bookmark_id)
        self.assertLessEqual(health_check.checked_at, timezone.now())

        bookmark.refresh_from_db()
        self.assertEqual(BookmarkHealthCheck.STATUS_OK, bookmark.health_check.status)

    @ALLOW_LOCALHOST
    def test_check_bookmark_replaces_previous_result(self):
        bookmark = self.setup_bookmark(url=self.server.url("/ok"))
        health_checks.check_bookmark(bookmark)
        first = bookmark.health_check

        bookmark.url = self.server.url("/missing")
        bookmark.save()
        health_checks.check_bookmark(bookmark)

        self.assertEqual(1, BookmarkHealthCheck.objects.count())
        bookmark.health_check.refresh_from_db()
        self.assertEqual(BookmarkHealthCheck.STATUS_ERROR, bookmark.health_check.status)
        self.assertEqual(first.id, bookmark.health_check.id)


class BatchSelectionTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self):
        self.user = self.get_or_create_test_user()
        self.other_user = User.objects.create_user(
            "otheruser", "other@example.com", "password123"
        )

    def _attach_health_check(self, bookmark: Bookmark, status: str, age_days: int):
        BookmarkHealthCheck.objects.create(
            bookmark=bookmark,
            status=status,
            detail="test",
            http_status_code=None,
            checked_at=timezone.now() - timezone.timedelta(days=age_days),
        )

    def test_batch_is_limited_to_batch_size(self):
        for _ in range(5):
            self.setup_bookmark(user=self.user)

        batch = health_checks.get_batch_bookmarks(self.user, limit=3)

        self.assertEqual(3, len(batch))

    def test_batch_prefers_never_checked_and_oldest_results(self):
        oldest = self.setup_bookmark(url="https://example.com/oldest")
        recent = self.setup_bookmark(url="https://example.com/recent")
        never_checked = self.setup_bookmark(url="https://example.com/never")
        self._attach_health_check(oldest, BookmarkHealthCheck.STATUS_OK, age_days=10)
        self._attach_health_check(recent, BookmarkHealthCheck.STATUS_OK, age_days=1)

        batch = health_checks.get_batch_bookmarks(self.user, limit=3)
        ids = [bookmark.id for bookmark in batch]

        self.assertEqual(never_checked.id, ids[0])
        self.assertEqual(oldest.id, ids[1])
        self.assertEqual(recent.id, ids[2])

    def test_batch_is_scoped_to_requesting_user(self):
        own = self.setup_bookmark(user=self.user, url="https://example.com/own")
        self.setup_bookmark(user=self.other_user, url="https://example.com/foreign")

        batch = health_checks.get_batch_bookmarks(self.user, limit=10)

        self.assertEqual([own.id], [bookmark.id for bookmark in batch])


class BatchRunTestCase(HealthCheckServerTestCase, BookmarkFactoryMixin):
    @ALLOW_LOCALHOST
    def test_run_batch_checks_each_bookmark_once_without_delay(self):
        first = self.setup_bookmark(url=self.server.url("/ok"))
        second = self.setup_bookmark(url=self.server.url("/missing"))

        checked = health_checks.run_health_check_batch(
            self.get_or_create_test_user(), [first, second], delay=0
        )

        self.assertEqual(2, checked)
        self.assertEqual(1, self.server.count("/ok"))
        self.assertEqual(1, self.server.count("/missing"))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(BookmarkHealthCheck.STATUS_OK, first.health_check.status)
        self.assertEqual(BookmarkHealthCheck.STATUS_ERROR, second.health_check.status)

    @ALLOW_LOCALHOST
    def test_run_batch_continues_after_failure_on_one_bookmark(self):
        from unittest import mock

        good = self.setup_bookmark(url=self.server.url("/ok"))
        bad = self.setup_bookmark(url=self.server.url("/missing"))

        real_check_bookmark = health_checks.check_bookmark

        def flaky_check_bookmark(bookmark):
            if bookmark.id == bad.id:
                raise RuntimeError("unexpected database failure")
            return real_check_bookmark(bookmark)

        with mock.patch.object(
            health_checks, "check_bookmark", side_effect=flaky_check_bookmark
        ):
            checked = health_checks.run_health_check_batch(
                self.get_or_create_test_user(), [good, bad], delay=0
            )

        # The failing bookmark does not abort the batch
        self.assertEqual(1, checked)
        good.refresh_from_db()
        self.assertEqual(BookmarkHealthCheck.STATUS_OK, good.health_check.status)
        self.assertFalse(BookmarkHealthCheck.objects.filter(bookmark=bad).exists())

    @ALLOW_LOCALHOST
    def test_invalid_url_is_recorded_as_unreachable_without_raising(self):
        bookmark = self.setup_bookmark(url="not a valid url")

        checked = health_checks.run_health_check_batch(
            self.get_or_create_test_user(), [bookmark], delay=0
        )

        self.assertEqual(1, checked)
        bookmark.refresh_from_db()
        self.assertEqual(
            BookmarkHealthCheck.STATUS_UNREACHABLE, bookmark.health_check.status
        )


class HealthCheckTaskTestCase(HealthCheckServerTestCase, BookmarkFactoryMixin):
    def setUp(self):
        super().setUp()
        huey.immediate = True
        huey.results = True
        huey.store_none = True
        # Clear locks that may be left over from previous tests
        huey.flush_locks()

    def tearDown(self):
        huey.flush_locks()
        huey.storage.flush_results()
        huey.immediate = False
        super().tearDown()

    @ALLOW_LOCALHOST
    @override_settings(LD_HEALTH_CHECK_BATCH_SIZE=10)
    def test_scheduled_task_checks_user_bookmarks_only(self):
        user = self.get_or_create_test_user()
        own = self.setup_bookmark(user=user, url=self.server.url("/ok"))
        other_user = User.objects.create_user(
            "otheruser", "other@example.com", "password123"
        )
        foreign = self.setup_bookmark(user=other_user, url=self.server.url("/missing"))

        started = tasks.schedule_health_checks(user)

        self.assertTrue(started)
        own.refresh_from_db()
        self.assertEqual(BookmarkHealthCheck.STATUS_OK, own.health_check.status)
        # The other user's bookmark must not have been touched
        self.assertFalse(BookmarkHealthCheck.objects.filter(bookmark=foreign).exists())
        self.assertEqual(0, self.server.count("/missing"))

    @ALLOW_LOCALHOST
    def test_second_batch_while_lock_is_held_does_not_start(self):
        user = self.get_or_create_test_user()
        self.setup_bookmark(user=user, url=self.server.url("/ok"))
        lock = tasks._health_check_lock(user.id)

        with lock:
            started = tasks.schedule_health_checks(user)

        self.assertFalse(started)
        # No request was made, so no target site was hit by the dropped batch
        self.assertEqual(0, self.server.count("/ok"))

    @ALLOW_LOCALHOST
    @override_settings(LD_HEALTH_CHECK_BATCH_SIZE=2)
    def test_task_respects_batch_size_bound(self):
        user = self.get_or_create_test_user()
        for _ in range(4):
            self.setup_bookmark(user=user, url=self.server.url("/ok"))

        tasks.schedule_health_checks(user)

        self.assertEqual(2, BookmarkHealthCheck.objects.count())
        self.assertEqual(2, self.server.count("/ok"))

    @override_settings(LD_DISABLE_BACKGROUND_TASKS=True)
    def test_scheduling_is_refused_when_background_tasks_disabled(self):
        user = self.get_or_create_test_user()
        self.setup_bookmark(user=user, url=self.server.url("/ok"))

        self.assertFalse(tasks.schedule_health_checks(user))
        self.assertEqual(0, BookmarkHealthCheck.objects.count())

    @ALLOW_LOCALHOST
    def test_task_dropped_when_lock_is_already_held(self):
        user = self.get_or_create_test_user()
        self.setup_bookmark(user=user, url=self.server.url("/ok"))
        lock = tasks._health_check_lock(user.id)

        with lock:
            # Calling the task directly simulates a second queued instance
            tasks._run_health_checks_task(user.id)

        # Lock held => nothing was checked
        self.assertEqual(0, BookmarkHealthCheck.objects.count())
        self.assertEqual(0, self.server.count("/ok"))

    @ALLOW_LOCALHOST
    def test_locks_are_scoped_per_user(self):
        first_user = self.get_or_create_test_user()
        second_user = User.objects.create_user(
            "seconduser", "second@example.com", "password123"
        )
        self.setup_bookmark(user=first_user, url=self.server.url("/ok"))
        self.setup_bookmark(user=second_user, url=self.server.url("/ok"))
        first_lock = tasks._health_check_lock(first_user.id)

        with first_lock:
            # First user's batch is blocked, second user's can still start
            self.assertFalse(tasks.schedule_health_checks(first_user))
            self.assertTrue(tasks.schedule_health_checks(second_user))

        self.assertEqual(
            1, BookmarkHealthCheck.objects.filter(bookmark__owner=second_user).count()
        )

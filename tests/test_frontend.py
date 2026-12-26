"""Operational-surface tests for frontend.py (issues #90/#91/#92).

The service must leave a levelled, time-stamped operational trail:
  * the request handler emits one bounded line per request (method + path + status);
  * health/liveness probes are routed to DEBUG so a tight poller never floods the log;
  * the startup banner is emitted via the logger, not `print`.

It must also expose a standard, scrapable metrics surface (issue #92/#182): a
`GET /metrics` Prometheus text-exposition carrying a per-route request-duration
histogram and a per-work current-error gauge. Like the health probes it is
unauthenticated (a scraper must reach it), routed to DEBUG, and never raises --
degrading to an empty current-error series when the tracker is absent.

And every response helper must carry the baseline browser-protection headers
(issue #141): X-Content-Type-Options, Referrer-Policy, and X-Frame-Options.

And the tokenless Host trust boundary (issue #178, CWE-346): with no
WEBUI_TOKEN the loopback bind is the only network boundary, so a single,
strictly-parsed Host authority must be an exact loopback literal before any
routing -- a pure parser plus real ephemeral-server GET/POST regressions with
synthetic loaders (raw HTTP header control for missing/duplicate Host, never a
client that silently repairs them).

And failed requests are levelled by outcome (issue #185): 5xx access lines log
ERROR and 4xx WARNING whatever the path -- a failed health/metrics probe is
never hidden at DEBUG -- while successful polls keep the quiet DEBUG policy
and the inherited log_error diagnostic emits ERROR.

And request durations accumulate into *every* cumulative histogram bucket they
qualify for (issue #181): the bucket vector is asserted numerically, because
the pre-#181 loop broke out at the first boundary an observation exceeded,
dropping any request slower than the smallest boundary into no finite bucket
at all and misleading latency quantiles and threshold alerts.

And the histogram's label vocabulary is finite (issue #179, CWE-400): every
request path -- including unauthenticated rejections, which the handler
records in its finally -- canonicalises into a bounded set of real route
labels, so arbitrary attacker-supplied paths can never allocate permanent
histogram keys or inflate a /metrics scrape.

No Ollama or network dependency: a real ThreadingHTTPServer is bound to an ephemeral
port for the per-request tests, and the banner is exercised by running main() with
the server and config resolution mocked.
"""

import http.client
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import frontend  # noqa: E402
import viewdata  # noqa: E402


class _Capture(logging.Handler):
    """A logging.Handler that records emitted records in memory."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


class TestRequestLogging(unittest.TestCase):
    """Handler.log_message must emit one bounded, levelled line per request.

    Issue #185: the severity follows the response status -- 5xx ERROR and 4xx
    WARNING whatever the path (a failed probe is never hidden at DEBUG), while
    successful polls keep the quiet DEBUG policy and other successes stay INFO.
    The inherited log_error diagnostic likewise logs at ERROR.
    """

    def setUp(self):
        self.cap = _Capture()
        self.cap.setLevel(logging.DEBUG)
        frontend.log.addHandler(self.cap)
        self._old_level = frontend.log.level
        frontend.log.setLevel(logging.DEBUG)

    def tearDown(self):
        frontend.log.setLevel(self._old_level)
        frontend.log.removeHandler(self.cap)

    def _make_handler(self, path):
        """A Handler stand-in whose log_message can be driven without a socket."""
        handler = frontend.Handler.__new__(frontend.Handler)
        handler.client_address = ("127.0.0.1", 12345)
        handler.path = path
        handler._req_start = time.monotonic()
        return handler

    def test_request_emits_one_levelled_line_with_method_path_status(self):
        handler = self._make_handler("/api/overview?work=work1")
        # The stdlib calls: log_message('"%s" %s %s', requestline, str(code), str(size))
        handler.log_message('"%s" %s %s', "GET /api/overview?work=work1 HTTP/1.1", "200", "1234")
        self.assertEqual(len(self.cap.records), 1, "a single request yields one bounded line")
        record = self.cap.records[0]
        self.assertEqual(record.levelno, logging.INFO)
        message = record.getMessage()
        self.assertIn("GET", message)
        self.assertIn("/api/overview", message)
        self.assertIn("200", message)

    def test_health_path_routed_to_debug_not_info(self):
        handler = self._make_handler("/health")
        handler.log_message('"%s" %s %s', "GET /health HTTP/1.1", "200", "2")
        # Still one bounded line ...
        self.assertEqual(len(self.cap.records), 1)
        # ... but at DEBUG, so at the service's INFO level a poller sees nothing.
        self.assertEqual(self.cap.records[0].levelno, logging.DEBUG)
        info = [r for r in self.cap.records if r.levelno == logging.INFO]
        self.assertEqual(info, [], "health probe must not flood the INFO log")

    def test_one_request_emits_exactly_one_line(self):
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                resp.read()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        info = [r for r in self.cap.records if r.levelno == logging.INFO]
        self.assertEqual(len(info), 1, "a single request produces exactly one bounded line")
        self.assertIn("/", info[0].getMessage())

    def test_failure_status_levelled_by_status_regardless_of_path(self):
        # Issue #185: severity follows the response status, not the path -- a
        # 5xx is ERROR and a 4xx WARNING on every path, including every polled
        # health/metrics alias, so a failed probe is never hidden at DEBUG.
        polled = (*sorted(frontend.HEALTH_PROBE_PATHS), frontend.METRICS_PATH)
        for path in (*polled, "/api/tags", "/"):
            for status, level in (
                ("500", logging.ERROR),
                ("503", logging.ERROR),
                ("400", logging.WARNING),
                ("401", logging.WARNING),
                ("404", logging.WARNING),
            ):
                with self.subTest(path=path, status=status):
                    self.cap.records.clear()
                    handler = self._make_handler(path)
                    handler.log_message('"%s" %s %s', f"GET {path} HTTP/1.1", status, "3")
                    self.assertEqual(len(self.cap.records), 1, "one bounded line per request")
                    record = self.cap.records[0]
                    self.assertEqual(record.levelno, level)
                    message = record.getMessage()
                    self.assertIn("127.0.0.1", message)
                    self.assertIn(f"GET {path} HTTP/1.1", message)
                    self.assertIn(status, message)
                    self.assertRegex(message, r" \d+\.\d{2}s$")

    def test_success_keeps_quiet_polling_policy(self):
        # Issue #185 must not disturb the successful-request policy: polled
        # health/metrics lines stay DEBUG (quiet healthy polling) and other
        # successful requests stay INFO.
        for path in (*sorted(frontend.HEALTH_PROBE_PATHS), frontend.METRICS_PATH):
            with self.subTest(path=path):
                self.cap.records.clear()
                handler = self._make_handler(path)
                handler.log_message('"%s" %s %s', f"GET {path} HTTP/1.1", "200", "2")
                self.assertEqual(len(self.cap.records), 1)
                self.assertEqual(self.cap.records[0].levelno, logging.DEBUG)
        for path in ("/api/tags", "/"):
            with self.subTest(path=path):
                self.cap.records.clear()
                handler = self._make_handler(path)
                handler.log_message('"%s" %s %s', f"GET {path} HTTP/1.1", "200", "12")
                self.assertEqual(len(self.cap.records), 1)
                self.assertEqual(self.cap.records[0].levelno, logging.INFO)

    def test_access_status_reads_the_stdlib_shape_or_none(self):
        # The severity source (issue #185): only the stdlib access shape
        # carries a numeric status; every other shape reads as None and the
        # extraction never raises.
        fmt = '"%s" %s %s'
        self.assertEqual(frontend._access_status(fmt, ("GET / HTTP/1.1", "200", "-")), 200)
        self.assertEqual(frontend._access_status(fmt, ("GET / HTTP/1.1", "404", "-")), 404)
        self.assertIsNone(frontend._access_status("code %d, message %s", (500, "boom")))
        self.assertIsNone(frontend._access_status(fmt, ("GET / HTTP/1.1", "oops", "-")))
        self.assertIsNone(frontend._access_status(fmt, ("GET / HTTP/1.1", None, "-")))
        self.assertIsNone(frontend._access_status(fmt, ("GET / HTTP/1.1",)))

    def test_log_error_diagnostic_emits_error_not_polling_suppression(self):
        # Issue #185: the inherited log_error callback is a diagnostic, not an
        # access line -- on a polled path it must log at ERROR, where the old
        # success-path suppression would have demoted it to DEBUG.
        handler = self._make_handler("/health")
        handler.log_error("code %d, message %s", 500, "Internal Server Error")
        self.assertEqual(len(self.cap.records), 1)
        record = self.cap.records[0]
        self.assertEqual(record.levelno, logging.ERROR)
        message = record.getMessage()
        self.assertIn("127.0.0.1", message)
        self.assertIn("code 500, message Internal Server Error", message)

    def test_log_error_never_raises_on_unusual_formatting(self):
        # Issue #185: formatting must never raise inside the logging path --
        # a mis-shaped diagnostic still logs at ERROR, with its raw shape
        # preserved.
        handler = self._make_handler("/api/tags")
        handler.log_error("%s %s", "only-one-arg")  # not enough arguments
        handler.log_error("%d", "not-a-number")  # %d on a str
        handler.log_error("%(missing)s", {})  # missing mapping key
        self.assertEqual(len(self.cap.records), 3)
        self.assertTrue(all(record.levelno == logging.ERROR for record in self.cap.records))

    def test_real_server_500_logs_error_not_debug(self):
        # Issue #185 end-to-end: the write surface answers 500 when the current
        # config cannot be read; on the wire that failure must log at ERROR --
        # never hidden at DEBUG behind the polled-path policy.
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with NamedTemporaryFile(suffix=".json", delete=False) as cfg:
                missing = cfg.name
            os.unlink(missing)  # an absent config -> the read fails -> 500
            with (
                mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True),
                mock.patch.object(viewdata.DATA, "config_path", missing),
            ):
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/config",
                    data=json.dumps({"vision_model": "x"}).encode("utf-8"),
                    headers={
                        "Authorization": "Bearer s3cr3t",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                try:
                    urllib.request.urlopen(request, timeout=5)
                    self.fail("an unreadable config must answer 500")
                except urllib.error.HTTPError as err:
                    self.assertEqual(err.code, 500)
                    err.read()
            self.assertEqual(len(self.cap.records), 1, "exactly one line for the failed request")
            record = self.cap.records[0]
            self.assertEqual(record.levelno, logging.ERROR)
            message = record.getMessage()
            self.assertIn("/api/config", message)
            self.assertIn("500", message)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_real_server_401_logs_warning(self):
        # Issue #185 end-to-end: a gated data route without a credential
        # answers 401; the access line for that refusal must now log at
        # WARNING -- the severity the status carries, not INFO.
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/tags", timeout=5)
                    self.fail("a gated data route should be 401 without a credential")
                except urllib.error.HTTPError as err:
                    self.assertEqual(err.code, 401)
                    err.read()
            self.assertEqual(len(self.cap.records), 1)
            record = self.cap.records[0]
            self.assertEqual(record.levelno, logging.WARNING)
            self.assertIn("/api/tags", record.getMessage())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class TestStartupBanner(unittest.TestCase):
    """The startup banner must be emitted via the logger (levelled, time-stamped)."""

    def test_banner_emitted_via_logger(self):
        cap = _Capture()
        cap.setLevel(logging.DEBUG)
        frontend.log.addHandler(cap)
        old_level = frontend.log.level
        frontend.log.setLevel(logging.DEBUG)
        try:
            config = {
                "tracker_path": "tracker.json",
                "annotations_path": "annotations.jsonl",
                "exports_dir": Path("/tmp/visionkb-test-exports"),
                "thumbnails_dir": "thumbs",
            }
            resolve = mock.patch.object(
                frontend.config_loader, "resolve_environment", return_value=("testenv", config)
            )
            config_path = mock.patch.object(
                frontend.config_loader,
                "config_path_for",
                return_value="/tmp/visionkb-test/config.json",
            )
            server = mock.patch.object(frontend, "ThreadingHTTPServer", mock.MagicMock())
            argv = mock.patch("sys.argv", ["frontend.py"])
            with resolve, config_path, server, argv:
                frontend.main()
            info = [r for r in cap.records if r.levelno == logging.INFO]
            self.assertTrue(info, "the startup banner should be logged")
            joined = " ".join(r.getMessage() for r in info)
            self.assertIn("WebUI running at", joined)
            self.assertIn("tracker=", joined)
        finally:
            frontend.log.setLevel(old_level)
            frontend.log.removeHandler(cap)


class TestHealthProbe(unittest.TestCase):
    """The /health liveness route (issue #90).

    A server that is up but has no tracker/config data is still *healthy*, so the
    route must answer 200 even when the pipeline artifacts are absent and must
    never raise (a 500 would read as "unhealthy" to an orchestrator). A real
    ThreadingHTTPServer is bound to an ephemeral port, mirroring the existing
    per-request test above.
    """

    def _start_server(self):
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _stop():
            # Stop accepting, close the socket, then rejoin the worker thread.
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server

    def _get(self, server, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}{path}") as resp:
            status = resp.status
            body = json.loads(resp.read())
        return status, body

    def test_health_route_returns_200_ok_with_version(self):
        server = self._start_server()
        frontend._git_sha.cache_clear()
        status, body = self._get(server, "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertIsInstance(body.get("version"), str)
        self.assertTrue(body["version"])

    def test_all_probe_paths_answer_200(self):
        server = self._start_server()
        for path in frontend.HEALTH_PROBE_PATHS:
            status, body = self._get(server, path)
            self.assertEqual(status, 200, path)
            self.assertEqual(body["status"], "ok", path)

    def test_health_route_does_not_require_artifacts(self):
        # Pure liveness: a missing tracker/config (and their resolved paths) must
        # not 500 the probe -- the route never touches them.
        server = self._start_server()
        with (
            mock.patch.object(viewdata.DATA, "env_config", None),
            mock.patch.object(viewdata.DATA, "tracker_path", None),
            mock.patch.object(viewdata.DATA, "config_path", None),
        ):
            status, body = self._get(server, "/health")
        self.assertEqual(status, 200, "a missing artifact must not 500 the probe")
        self.assertEqual(body["status"], "ok")

    def test_health_route_never_raises_when_version_unavailable(self):
        # git unreachable must degrade the body to version "unknown", not a 500.
        server = self._start_server()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(frontend.subprocess, "run", side_effect=OSError("no git")),
        ):
            frontend._git_sha.cache_clear()
            status, body = self._get(server, "/health")
        self.assertEqual(status, 200, "a version-resolution failure must not 500 the probe")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["version"], "unknown")

    def test_git_sha_prefers_env_over_git(self):
        with mock.patch.dict(os.environ, {"GIT_SHA": "deadbeef123"}, clear=True):
            frontend._git_sha.cache_clear()
            self.assertEqual(frontend._git_sha(), "deadbeef123")

    def test_git_sha_degrades_to_unknown_without_git(self):
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(frontend.subprocess, "run", side_effect=OSError("no git")),
        ):
            frontend._git_sha.cache_clear()
            self.assertEqual(frontend._git_sha(), "unknown")


class TestMetricsSurface(unittest.TestCase):
    """The /metrics scrape endpoint + its two series (issue #92).

    A minimal, stdlib-only Prometheus text-exposition. It must be unauthenticated
    (a scraper must reach it), routed to DEBUG so a tight scrape loop never floods
    the INFO log,     and must never raise -- degrading to an empty current-error series
    when the tracker is absent, so a scrape never reads 500.
    """

    def _start_server(self):
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server

    def _get_text(self, server, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}{path}") as resp:
            return resp.status, resp.read().decode("utf-8"), resp.headers.get("Content-Type", "")

    def test_metrics_route_returns_200_text_exposition(self):
        server = self._start_server()
        status, body, ctype = self._get_text(server, "/metrics")
        self.assertEqual(status, 200)
        self.assertIn("text/plain", ctype)
        self.assertIn("http_request_duration_seconds", body)
        self.assertIn("# TYPE tasks_in_error gauge", body)
        self.assertNotIn("tasks_failed_total", body)

    def test_metrics_route_unauthenticated_even_with_token(self):
        # A scraper must reach the surface without a token; a 401 would read as
        # "unscrapable". A gated data route must still be refused by the same server.
        server = self._start_server()
        with mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True):
            status, _, _ = self._get_text(server, "/metrics")
            self.assertEqual(status, 200, "/metrics must stay open for a scraper")
            try:
                self._get_text(server, "/api/tags")
                self.fail("a gated data route should be 401 without a credential")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 401)

    def test_metrics_never_raises_without_tracker(self):
        # A missing tracker must not 500 the scrape -- the current-error series degrades
        # to empty and the request-duration histogram is emitted regardless.
        server = self._start_server()
        with mock.patch.object(viewdata.DATA, "tracker_path", None):
            status, body, _ = self._get_text(server, "/metrics")
        self.assertEqual(status, 200, "a missing tracker must not 500 the scrape")
        self.assertIn("http_request_duration_seconds", body)
        self.assertIn("# TYPE tasks_in_error gauge", body)

    def test_metrics_route_tracks_retries_to_zero_on_real_scrape(self):
        tasks = {
            "a": {"work_name": "work1", "status": "error"},
            "b": {"work_name": "work1", "status": "error"},
            "c": {"work_name": "work2", "status": "finished"},
        }
        server = self._start_server()
        with mock.patch.object(viewdata.DATA, "load_tracker", return_value=({}, tasks, {})):
            _, body, _ = self._get_text(server, "/metrics")
            self.assertIn('tasks_in_error{work="work1"} 2', body)
            self.assertIn('tasks_in_error{work="work2"} 0', body)

            tasks["b"]["status"] = "finished"
            _, body, _ = self._get_text(server, "/metrics")
            self.assertIn('tasks_in_error{work="work1"} 1', body)

            tasks["a"]["status"] = "finished"
            _, body, _ = self._get_text(server, "/metrics")
            self.assertIn('tasks_in_error{work="work1"} 0', body)
            self.assertIn('tasks_in_error{work="work2"} 0', body)
            self.assertNotIn("tasks_failed_total", body)

    def test_request_duration_histogram_records_route(self):
        server = self._start_server()
        # A prior request (the probe) is observed by the time the next scrape renders.
        self._get_text(server, "/health")
        time.sleep(0.1)
        _, body, _ = self._get_text(server, "/metrics")
        self.assertIn('route="/health"', body)
        self.assertIn('http_request_duration_seconds_count{route="/health"}', body)
        self.assertIn('http_request_duration_seconds_bucket{le="Inf",route="/health"}', body)

    def test_metrics_path_routed_to_debug_not_info(self):
        # A tight scrape loop must not flood the operational (INFO) log.
        cap = _Capture()
        cap.setLevel(logging.DEBUG)
        frontend.log.addHandler(cap)
        old_level = frontend.log.level
        frontend.log.setLevel(logging.DEBUG)
        try:
            handler = frontend.Handler.__new__(frontend.Handler)
            handler.client_address = ("127.0.0.1", 12345)
            handler.path = "/metrics"
            handler._req_start = time.monotonic()
            handler.log_message('"%s" %s %s', "GET /metrics HTTP/1.1", "200", "999")
            self.assertEqual(len(cap.records), 1)
            self.assertEqual(cap.records[0].levelno, logging.DEBUG)
        finally:
            frontend.log.setLevel(old_level)
            frontend.log.removeHandler(cap)


class TestMetricsRendering(unittest.TestCase):
    """The pure helpers behind the two series (no server, no tracker)."""

    def test_count_tasks_in_error_tracks_error_backlog_by_work(self):
        tasks = {
            "a": {"work_name": "work1", "status": "error", "last_error": "boom"},
            "b": {"work_name": "work1", "status": "error"},
            "c": {"work_name": "work2", "status": "error"},
            "d": {"work_name": "work1", "status": "finished"},
            "e": {"work_name": "work1", "status": "pending"},
        }
        self.assertEqual(frontend.count_tasks_in_error(tasks), {"work1": 2, "work2": 1})
        tasks["b"]["status"] = "finished"
        self.assertEqual(frontend.count_tasks_in_error(tasks), {"work1": 1, "work2": 1})
        tasks["a"]["status"] = "finished"
        tasks["c"]["status"] = "finished"
        self.assertEqual(frontend.count_tasks_in_error(tasks), {"work1": 0, "work2": 0})

    def test_count_tasks_in_error_ignores_non_dict_and_preserves_zero_work(self):
        # Non-dict values and an empty map must never raise; empty -> empty mapping
        # (the "empty series on tracker absence" degradation).
        self.assertEqual(frontend.count_tasks_in_error({}), {})
        self.assertEqual(
            frontend.count_tasks_in_error({"x": "not-a-dict"}),
            {},
        )
        self.assertEqual(
            frontend.count_tasks_in_error(
                {
                    "x": {"status": "error"},
                    "y": {"work_name": "work1", "status": "finished"},
                }
            ),
            {"unknown": 1, "work1": 0},
        )

    def test_render_metrics_degrades_to_empty_series_on_tracker_absence(self):
        # A tracker read that raises (here: an uninitialised path) degrades the
        # current-error series to empty without raising.
        with mock.patch.object(viewdata.DATA, "tracker_path", None):
            body = frontend.render_metrics().decode("utf-8")
        self.assertNotIn("tasks_in_error{", body)
        self.assertIn("# TYPE tasks_in_error gauge", body)

    def test_render_metrics_emits_current_errors_and_zero_from_task_map(self):
        tasks = {
            "a": {"work_name": "work1", "status": "error"},
            "b": {"work_name": "work2", "status": "finished"},
        }
        body = frontend.render_metrics(tasks=tasks).decode("utf-8")
        self.assertIn('tasks_in_error{work="work1"} 1', body)
        self.assertIn('tasks_in_error{work="work2"} 0', body)
        self.assertNotIn("tasks_failed_total", body)

    def test_route_label_bounded_and_prefixes_thumb(self):
        self.assertEqual(frontend._route_label("/api/overview?work=work1"), "/api/overview")
        self.assertEqual(frontend._route_label("/thumb/abc123.jpg"), "/thumb/")
        self.assertEqual(frontend._route_label(""), "-")
        self.assertEqual(frontend._route_label(None), "-")

    def test_thumb_path_confined_to_thumb_dir(self):
        # Issue #83 (CWE-22): ../ and absolute names must not escape THUMB_DIR.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            thumbs = Path(tmp) / "thumbs"
            thumbs.mkdir()
            (thumbs / "shot-1.jpg").write_bytes(b"jpg")
            (Path(tmp) / "secret.jpg").write_bytes(b"secret")
            with mock.patch.object(viewdata.DATA, "thumb_dir", str(thumbs)):
                self.assertEqual(
                    viewdata.DATA._thumb_path_for("shot-1.png"),
                    os.path.abspath(thumbs / "shot-1.jpg"),
                )
                for bad in (
                    "../secret.jpg",
                    "../../secret.jpg",
                    "..\\secret.jpg",
                    str(Path(tmp) / "secret.jpg"),
                    "..",
                    ".",
                    "",
                    None,
                ):
                    self.assertIsNone(viewdata.DATA._thumb_path_for(bad), bad)

    def test_metric_label_escapes_injection(self):
        # A crafted path with a quote / backslash / newline must be escaped so it
        # cannot break the Prometheus text format or inject a new exposition line.
        escaped = frontend._metric_label('a"b\\c\nd')
        self.assertNotIn("\n", escaped, "a newline must never inject a new exposition line")
        self.assertIn('\\"', escaped, "a double quote must be backslash-escaped")
        self.assertIn("\\\\", escaped, "a backslash must be escaped")


class TestHistogramBucketAccumulation(unittest.TestCase):
    """Numerical regressions for the cumulative bucket vector (issue #181).

    The storage contract is cumulative: bucket ``i`` holds the number of
    observations <= ``METRICS_HISTOGRAM_BUCKETS[i]``. Because the boundaries
    ascend, a single observation qualifies *every* boundary at or above it --
    the pre-#181 loop broke out at the first boundary the observation exceeded,
    so any request slower than 5 ms incremented no finite bucket at all. These
    tests assert exact bucket vectors, not exposition-string presence.

    The recorded routes are real router paths: since issue #179 every path is
    canonicalised into the finite ROUTE_LABELS vocabulary inside
    record_request_duration, so an arbitrary label would collapse to /unknown.
    """

    def setUp(self):
        # Isolate the in-process histogram so each test starts from empty and
        # the suite's own route entries are restored afterwards.
        saved = dict(frontend._request_histogram)
        frontend._request_histogram.clear()
        self.addCleanup(self._restore_histogram, saved)

    @staticmethod
    def _restore_histogram(saved):
        frontend._request_histogram.clear()
        frontend._request_histogram.update(saved)

    def test_slow_observation_increments_all_qualifying_buckets(self):
        # The synthetic 0.2-second observation: every boundary >= 0.25 (i.e.
        # every bucket that can contain it) becomes 1; the smaller ones stay 0.
        frontend.record_request_duration("/api/overview", 0.2)
        entry = frontend._request_histogram["/api/overview"]
        self.assertEqual(entry["count"], 1)
        self.assertAlmostEqual(entry["sum"], 0.2)
        self.assertEqual(
            entry["buckets"],
            [1 if boundary >= 0.25 else 0 for boundary in frontend.METRICS_HISTOGRAM_BUCKETS],
        )
        # The rendered surface must agree: finite buckets >= 0.25 are 1 and the
        # infinite bucket equals the count.
        body = frontend.render_metrics(tasks={}).decode("utf-8")
        for boundary in frontend.METRICS_HISTOGRAM_BUCKETS:
            count = 1 if boundary >= 0.25 else 0
            line = (
                f'http_request_duration_seconds_bucket{{le="{frontend._fmt_le(boundary)}",'
                f'route="/api/overview"}} {count}'
            )
            self.assertIn(line, body)
        self.assertIn(
            'http_request_duration_seconds_bucket{le="Inf",route="/api/overview"} 1', body
        )

    def test_bucket_vector_equals_observations_le_boundary(self):
        # For observations [0, 0.005, 0.006, 0.2, 10, 11], every finite bucket
        # equals the number of observations <= its boundary; count is 6 and the
        # sum matches the observations.
        observations = [0, 0.005, 0.006, 0.2, 10, 11]
        for observation in observations:
            frontend.record_request_duration("/api/timeline", observation)
        entry = frontend._request_histogram["/api/timeline"]
        self.assertEqual(
            entry["buckets"],
            [
                sum(1 for obs in observations if obs <= boundary)
                for boundary in frontend.METRICS_HISTOGRAM_BUCKETS
            ],
        )
        self.assertEqual(
            entry["buckets"],
            [2, 3, 3, 3, 3, 4, 4, 4, 4, 4, 5],
            "hard-coded expectation guards the cumulative contract itself",
        )
        self.assertEqual(entry["count"], 6)
        self.assertAlmostEqual(entry["sum"], sum(observations))

    def test_exact_boundary_is_inclusive(self):
        # An observation exactly on a boundary belongs in that bucket and every
        # larger one (inclusive le semantics).
        frontend.record_request_duration("/api/record", 0.25)
        entry = frontend._request_histogram["/api/record"]
        self.assertEqual(entry["buckets"], [0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1])
        self.assertEqual(entry["count"], 1)
        self.assertAlmostEqual(entry["sum"], 0.25)

    def test_observation_above_max_boundary_still_counts(self):
        # Above the largest finite boundary (10 s) the observation still
        # increments count/sum -- and the rendered infinite bucket, which is
        # emitted from the count -- but no finite bucket.
        frontend.record_request_duration("/api/telemetry", 11)
        entry = frontend._request_histogram["/api/telemetry"]
        self.assertEqual(entry["buckets"], [0] * len(frontend.METRICS_HISTOGRAM_BUCKETS))
        self.assertEqual(entry["count"], 1)
        self.assertAlmostEqual(entry["sum"], 11)
        body = frontend.render_metrics(tasks={}).decode("utf-8")
        self.assertIn(
            'http_request_duration_seconds_bucket{le="Inf",route="/api/telemetry"} 1', body
        )
        self.assertIn('http_request_duration_seconds_count{route="/api/telemetry"} 1', body)

    def test_invalid_durations_remain_ignored(self):
        # Negative, non-finite and non-numeric durations are ignored (the
        # pre-#181 guard, unchanged): no entry is created for a route that has
        # only seen invalid observations, and an existing entry is untouched.
        ignored = (-0.5, float("nan"), float("inf"), "0.1", None)
        for bad in ignored:
            frontend.record_request_duration("/api/logs", bad)
            self.assertNotIn("/api/logs", frontend._request_histogram)
        frontend.record_request_duration("/api/works", 0.1)
        entry = frontend._request_histogram["/api/works"]
        snapshot = (entry["sum"], entry["count"], list(entry["buckets"]))
        for bad in ignored:
            frontend.record_request_duration("/api/works", bad)
        self.assertEqual(
            (entry["sum"], entry["count"], list(entry["buckets"])),
            snapshot,
            "an invalid observation must not move sum, count or any bucket",
        )


class TestRouteLabelCardinality(unittest.TestCase):
    """The histogram label vocabulary is finite (issue #179, CWE-400).

    Unauthenticated request paths used to become permanent histogram keys:
    every unique /api/<arbitrary> request allocated a new entry (the handler
    records in its finally, even for a rejected 401), memory was never
    reclaimed, and each /metrics scrape copied, sorted and serialised the
    growing map -- an unauthenticated resource-exhaustion amplifier. The fix
    maps every request path into a finite vocabulary -- the known route
    labels, /thumb/, /unknown and "-" -- inside both the HTTP observation
    path and record_request_duration itself, so a direct caller cannot
    bypass the bound. These tests assert exact aggregate counts and finite
    key membership, never timing or memory thresholds.
    """

    def setUp(self):
        # Isolate the in-process histogram so each test starts from empty and
        # the suite's own route entries are restored afterwards.
        saved = dict(frontend._request_histogram)
        frontend._request_histogram.clear()
        self.addCleanup(self._restore_histogram, saved)

    @staticmethod
    def _restore_histogram(saved):
        frontend._request_histogram.clear()
        frontend._request_histogram.update(saved)

    def _start_server(self):
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server

    def test_two_thousand_distinct_direct_paths_stay_bounded(self):
        # The acceptance-criteria floor: 2,000 distinct attacker paths fed
        # directly through record_request_duration collapse into the single
        # /unknown label -- one aggregate entry, no per-path keys, and the
        # duration still accumulates (0.25 s is exact in binary floating
        # point, so the sum is asserted exactly).
        for i in range(2000):
            frontend.record_request_duration(f"/api/unique-audit-{i}", 0.25)
        self.assertEqual(set(frontend._request_histogram), {"/unknown"})
        entry = frontend._request_histogram["/unknown"]
        self.assertEqual(entry["count"], 2000)
        self.assertEqual(entry["sum"], 500.0)
        self.assertNotIn("/api/unique-audit-0", frontend._request_histogram)
        self.assertNotIn("/api/unique-audit-1999", frontend._request_histogram)

    def test_known_routes_and_thumb_keep_their_labels(self):
        # Known route labels retain their current meaning: real routes are
        # labelled as-is (query stripped), /thumb/* aggregates to /thumb/,
        # unknown paths collapse to /unknown, and blank or malformed targets
        # (including a non-origin-form absolute-form URI) collapse to "-".
        self.assertEqual(frontend._route_label("/api/overview?work=work1"), "/api/overview")
        self.assertEqual(frontend._route_label("/api/tags"), "/api/tags")
        self.assertEqual(frontend._route_label("/metrics"), "/metrics")
        self.assertEqual(frontend._route_label("/health"), "/health")
        self.assertEqual(frontend._route_label("/app.js"), "/app.js")
        self.assertEqual(frontend._route_label("/"), "/")
        self.assertEqual(frontend._route_label("/index.html"), "/index.html")
        self.assertEqual(frontend._route_label("/thumb/abc123.jpg?original=1"), "/thumb/")
        self.assertEqual(frontend._route_label("/api/no-such-route"), "/unknown")
        self.assertEqual(frontend._route_label("/nope?x=1"), "/unknown")
        self.assertEqual(frontend._route_label(""), "-")
        self.assertEqual(frontend._route_label(None), "-")
        self.assertEqual(frontend._route_label("http://127.0.0.1/api/tags"), "-")

    def test_direct_call_cannot_bypass_the_bound(self):
        # record_request_duration canonicalises internally: a known route
        # keeps its literal label, arbitrary route text lands in /unknown,
        # and a non-string target lands in "-".
        frontend.record_request_duration("/api/overview", 0.1)
        frontend.record_request_duration("/whatever-auditor-1", 0.1)
        frontend.record_request_duration("/whatever-auditor-2", 0.1)
        frontend.record_request_duration(123, 0.1)
        self.assertEqual(set(frontend._request_histogram), {"/api/overview", "/unknown", "-"})
        self.assertEqual(frontend._request_histogram["/api/overview"]["count"], 1)
        self.assertEqual(frontend._request_histogram["/unknown"]["count"], 2)
        self.assertEqual(frontend._request_histogram["-"]["count"], 1)

    def test_http_rejections_aggregate_into_unknown(self):
        # The issue's reproduction over a real server: distinct unauthenticated
        # /api/ paths (all 401) and unknown paths (all 404) leave no raw path
        # in the map or in the /metrics scrape; the rejections aggregate under
        # /unknown. One persistent connection keeps the observation order
        # deterministic: each request is fully recorded (the handler's finally)
        # before the next one is served, and the scrape's own request is
        # recorded only after its body has been rendered.
        server = self._start_server()
        with mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            self.addCleanup(conn.close)
            rejected = 0
            for i in range(15):
                conn.request("GET", f"/api/unique-audit-{i}")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 401)
                resp.read()
                rejected += 1
            for i in range(10):
                conn.request("GET", f"/nope-unique-audit-{i}")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 404)
                resp.read()
                rejected += 1
            conn.request("GET", "/metrics")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
        # No raw attacker path survives as a histogram key or in the scrape.
        for i in range(15):
            self.assertNotIn(f"/api/unique-audit-{i}", frontend._request_histogram)
        for i in range(10):
            self.assertNotIn(f"/nope-unique-audit-{i}", body)
        # Every retained key is a member of the finite vocabulary ...
        self.assertTrue(set(frontend._request_histogram) <= set(frontend.ROUTE_LABELS))
        # ... the rejected requests aggregate under /unknown with an exact
        # count, and the scrape body carries exactly that one label.
        labels = set(re.findall(r'route="([^"]*)"', body))
        self.assertEqual(labels, {"/unknown"})
        self.assertIn(f'http_request_duration_seconds_count{{route="/unknown"}} {rejected}', body)
        self.assertEqual(frontend._request_histogram["/unknown"]["count"], rejected)

    def test_http_thumb_rejections_aggregate_into_thumb_label(self):
        # /thumb/* keeps its aggregated label even for rejected requests: the
        # per-file tail never becomes a key, and the rejections aggregate under
        # /thumb/ with an exact count.
        server = self._start_server()
        with mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            self.addCleanup(conn.close)
            for i in range(8):
                conn.request("GET", f"/thumb/unique-audit-{i}.jpg")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 401)
                resp.read()
            conn.request("GET", "/metrics")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
        for i in range(8):
            self.assertNotIn(f"/thumb/unique-audit-{i}.jpg", frontend._request_histogram)
        self.assertTrue(set(frontend._request_histogram) <= set(frontend.ROUTE_LABELS))
        self.assertEqual(frontend._request_histogram["/thumb/"]["count"], 8)
        labels = set(re.findall(r'route="([^"]*)"', body))
        self.assertEqual(labels, {"/thumb/"})


class TestAccessControlHelpers(unittest.TestCase):
    """Pure helpers for the issue #81 token gate + config hardening (no server)."""

    def test_loopback_only_classification(self):
        self.assertTrue(frontend._host_is_loopback_only("127.0.0.1"))
        self.assertTrue(frontend._host_is_loopback_only("::1"))
        self.assertTrue(frontend._host_is_loopback_only("localhost"))
        self.assertTrue(frontend._host_is_loopback_only("127.5.5.5"))
        # A non-loopback bind exposes the service, so it must require a secret.
        self.assertFalse(frontend._host_is_loopback_only("0.0.0.0"))
        self.assertFalse(frontend._host_is_loopback_only("::"))
        self.assertFalse(frontend._host_is_loopback_only("192.168.1.5"))
        self.assertFalse(frontend._host_is_loopback_only(""))
        # A non-literal hostname is treated as exposed (fail closed), not loopback.
        self.assertFalse(frontend._host_is_loopback_only("somehost"))

    def test_ollama_base_loopback_and_lan_allowed(self):
        for url in (
            "http://127.0.0.1:11434",
            "http://localhost:11434",
            "http://192.168.1.50:11434",
            "http://10.0.0.5:11434",
            "http://host.docker.internal:11434",
        ):
            self.assertIsNone(frontend._validate_ollama_base(url), url)

    def test_ollama_base_off_box_refused(self):
        # A public endpoint or attacker hostname is a data-exfil channel (CWE-918).
        for url in (
            "http://attacker.example.com:11434",
            "http://8.8.8.8:11434",
            "ftp://127.0.0.1:11434",
            "",
        ):
            self.assertIsNotNone(frontend._validate_ollama_base(url), url)

    def test_source_dir_system_roots_refused(self):
        self.assertIsNotNone(frontend._validate_source_dir(["/"]))
        self.assertIsNotNone(frontend._validate_source_dir(["/etc"]))
        self.assertIsNotNone(frontend._validate_source_dir(["/etc/passwd"]))
        self.assertIsNone(frontend._validate_source_dir(["/Users/foo/screenshots"]))
        self.assertIsNone(frontend._validate_source_dir(["~/screenshots"]))

    def test_session_signature_stable_and_token_bound(self):
        self.assertEqual(frontend._session_signature("tok"), frontend._session_signature("tok"))
        self.assertNotEqual(
            frontend._session_signature("tok"), frontend._session_signature("other")
        )


class TestRouteAuth(unittest.TestCase):
    """The token gate on the data + write routes (issue #81)."""

    def _start(self):
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server

    def _status(self, server, path, token=None, method="GET", body=None, cookie=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}{path}", method=method
        )
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        if cookie is not None:
            req.add_header("Cookie", cookie)
        if body is not None:
            req.data = json.dumps(body).encode("utf-8")
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.headers.get("Set-Cookie", "")
        except urllib.error.HTTPError as err:
            return err.code, ""

    def _write_target(self):
        name = None
        with NamedTemporaryFile(suffix=".json", delete=False) as cfg:
            cfg.write(json.dumps({"vision_model": "old"}).encode("utf-8"))
            name = cfg.name
        self.addCleanup(os.unlink, name)
        return name

    def test_health_and_shell_open_without_token(self):
        server = self._start()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self._status(server, "/health")[0], 200)
            self.assertEqual(self._status(server, "/")[0], 200)

    def test_data_route_open_without_token(self):
        server = self._start()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self._status(server, "/api/tags")[0], 200)

    def test_data_route_gated_when_token_set(self):
        server = self._start()
        with mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True):
            self.assertEqual(self._status(server, "/api/tags")[0], 401)
            self.assertEqual(self._status(server, "/api/tags", token="s3cr3t")[0], 200)
            self.assertEqual(self._status(server, "/api/tags", token="wrong")[0], 401)
            self.assertEqual(self._status(server, "/thumb/x.jpg")[0], 401)

    def test_shell_issues_session_cookie(self):
        server = self._start()
        with mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True):
            _, set_cookie = self._status(server, "/")
            self.assertIn("WEBUI_SESSION=", set_cookie)
            # Reduce the Set-Cookie line to just the cookie pair sent on requests.
            pair = set_cookie.split(";")[0]
            # The signed cookie alone authorizes a subsequent data request ...
            self.assertEqual(self._status(server, "/api/tags", cookie=pair)[0], 200)
            # ... and a tampered signature is rejected.
            self.assertEqual(self._status(server, "/api/tags", cookie=pair + "deadbeef")[0], 401)

    def test_write_disabled_without_token(self):
        # The core of the issue: a bare (loopback) start cannot be reconfigured.
        server = self._start()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                self._status(server, "/api/config", method="POST", body={"vision_model": "x"})[0],
                401,
            )

    def test_write_gated_by_token(self):
        cfg = self._write_target()
        server = self._start()
        with (
            mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True),
            mock.patch.object(viewdata.DATA, "config_path", cfg),
        ):
            self.assertEqual(
                self._status(server, "/api/config", method="POST", body={"vision_model": "x"})[0],
                401,
            )
            self.assertEqual(
                self._status(
                    server, "/api/config", method="POST", body={"vision_model": "x"}, token="nope"
                )[0],
                401,
            )
            status, _ = self._status(
                server, "/api/config", method="POST", body={"vision_model": "new"}, token="s3cr3t"
            )
            self.assertEqual(status, 200)
            with open(cfg, encoding="utf-8") as fh:
                self.assertEqual(json.loads(fh.read())["vision_model"], "new")

    def test_write_rejects_offbox_ollama_base(self):
        # SSRF guard: even an authenticated write cannot redirect the pipeline off-box.
        cfg = self._write_target()
        server = self._start()
        with (
            mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True),
            mock.patch.object(viewdata.DATA, "config_path", cfg),
        ):
            status, _ = self._status(
                server,
                "/api/config",
                method="POST",
                body={"ollama_base": "http://attacker.example.com:11434"},
                token="s3cr3t",
            )
            self.assertEqual(status, 400)

    def test_write_rejects_system_source_dir(self):
        cfg = self._write_target()
        server = self._start()
        with (
            mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True),
            mock.patch.object(viewdata.DATA, "config_path", cfg),
        ):
            status, _ = self._status(
                server, "/api/config", method="POST", body={"source_dir": ["/etc"]}, token="s3cr3t"
            )
            self.assertEqual(status, 400)


class TestSecurityHeaders(unittest.TestCase):
    """Every response helper must carry the baseline security headers (issue #141).

    The WebUI is loopback-only by default, but when an operator publishes it on a
    non-loopback interface (WEBUI_PUBLISH, issue #81) these are the standard
    baseline headers for any web-exposed surface (CWE-693): nosniff, a referrer
    policy, and clickjacking protection. All four response helpers -- JSON, the 401
    challenge, static files, and the metrics scrape -- must carry them.
    """

    EXPECTED_HEADERS = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "X-Frame-Options": "SAMEORIGIN",
    }

    def _start(self):
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server

    def _get(self, server, path):
        # The parsed headers outlive the response object, so they can be asserted
        # after the body has been read and the connection closed.
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}{path}") as resp:
            resp.read()
            return resp.status, resp.headers

    def _assert_security_headers(self, headers, where):
        for name, value in self.EXPECTED_HEADERS.items():
            self.assertEqual(headers.get(name), value, f"{where}: missing {name}")

    def test_json_response_carries_security_headers(self):
        server = self._start()
        status, headers = self._get(server, "/health")
        self.assertEqual(status, 200)
        self._assert_security_headers(headers, "/health")

    def test_static_file_response_carries_security_headers(self):
        server = self._start()
        status, headers = self._get(server, "/")
        self.assertEqual(status, 200)
        self._assert_security_headers(headers, "/")

    def test_metrics_response_carries_security_headers(self):
        server = self._start()
        status, headers = self._get(server, "/metrics")
        self.assertEqual(status, 200)
        self._assert_security_headers(headers, "/metrics")

    def test_unauthorized_challenge_carries_security_headers(self):
        # The 401 challenge is a response too -- it must carry the headers as well.
        server = self._start()
        with mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True):
            try:
                self._get(server, "/api/tags")
                self.fail("a gated data route should be 401 without a credential")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 401)
                self._assert_security_headers(err.headers, "/api/tags (401)")


class TestBindPolicy(unittest.TestCase):
    """main() refuses a non-loopback bind without a shared secret (issue #81)."""

    def _run_main(self, host, with_token):
        config = {
            "tracker_path": "tracker.json",
            "annotations_path": "annotations.jsonl",
            "exports_dir": Path("/tmp/visionkb-bindpolicy-exports"),
            "thumbnails_dir": "thumbs",
        }
        resolve = mock.patch.object(
            frontend.config_loader, "resolve_environment", return_value=("e", config)
        )
        config_path = mock.patch.object(
            frontend.config_loader,
            "config_path_for",
            return_value="/tmp/visionkb-bindpolicy/config.json",
        )
        server = mock.patch.object(frontend, "ThreadingHTTPServer", mock.MagicMock())
        argv = mock.patch("sys.argv", ["frontend.py", "--host", host])
        env = {"WEBUI_TOKEN": "s3cr3t"} if with_token else {}
        with resolve, config_path, server, argv, mock.patch.dict(os.environ, env, clear=True):
            try:
                frontend.main()
                return None  # started without a SystemExit
            except SystemExit as exc:
                return exc.code

    def test_non_loopback_refused_without_token(self):
        self.assertEqual(self._run_main("0.0.0.0", with_token=False), 2)
        self.assertEqual(self._run_main("::", with_token=False), 2)

    def test_non_loopback_allowed_with_token(self):
        self.assertIsNone(self._run_main("0.0.0.0", with_token=True))

    def test_loopback_allowed_without_token(self):
        self.assertIsNone(self._run_main("127.0.0.1", with_token=False))


class TestHostAuthorityParser(unittest.TestCase):
    """The strict, DNS-free Host authority parser (issue #178, CWE-346).

    Pure function, no sockets: exact ``localhost``, dotted-quad IPv4 in
    127.0.0.0/8, or bracketed IPv6 ``::1`` -- each with an optional valid
    decimal port (1-65535) -- is ALLOWED; a syntactically valid non-loopback
    host is FOREIGN (403); anything outside the grammar is MALFORMED (400).
    """

    def test_exact_loopback_authorities_allowed(self):
        for host in (
            "localhost",
            "localhost:8000",
            "LOCALHOST",  # hostnames are case-insensitive
            "LocalHost:123",
            "127.0.0.1",
            "127.0.0.1:8000",
            "127.5.5.5",  # any 127.0.0.0/8 literal
            "127.255.255.254",
            "[::1]",
            "[::1]:8000",
            "[0:0:0:0:0:0:0:1]",  # the fully expanded ::1 form
            "localhost:1",  # lowest valid port
            "localhost:65535",  # highest valid port
        ):
            self.assertEqual(frontend._parse_host_authority(host), frontend.HOST_ALLOWED, host)

    def test_valid_non_loopback_hosts_are_foreign(self):
        for host in (
            "attacker.example",
            "attacker.example:8000",
            "localhost.attacker.example",  # a suffix match is not the exact name
            "sub.localhost",  # a subdomain of localhost is not the exact name
            "192.168.1.5",
            "8.8.8.8",
            "[2001:db8::1]",
            "[::ffff:127.0.0.1]",  # IPv4-mapped, not the ::1 loopback literal
        ):
            self.assertEqual(frontend._parse_host_authority(host), frontend.HOST_FOREIGN, host)

    def test_malformed_authorities_are_refused(self):
        # Outside the grammar entirely: empty, userinfo, commas, whitespace,
        # URL paths, wildcards, unbracketed IPv6, trailing-colon ports, and
        # non-string input.
        for host in (
            "",
            None,
            123,
            b"localhost",
            "user@localhost",
            "localhost,evil.example",
            "localhost, evil.example",
            "local host",
            " localhost",
            "localhost ",
            "localhost/",
            "localhost?x=1",
            "*.localhost",
            "localhost.",
            "::1",  # unbracketed IPv6 is never a valid authority
            "[::1]x",
            "[::1]:",
            "[127.0.0.1]",  # brackets are IPv6-only
            "999.1.1.1",  # an out-of-range octet is not a valid IPv4 literal
        ):
            self.assertEqual(frontend._parse_host_authority(host), frontend.HOST_MALFORMED, host)

    def test_zone_ids_are_refused_before_parsing(self):
        # ipaddress accepts scope IDs on Python 3.9+ ("[::1%lo0]" parses as
        # loopback!), so the parser must reject "%" before it ever parses.
        for host in ("[fe80::1%eth0]", "[fe80::1%25eth0]", "[::1%lo0]"):
            self.assertEqual(frontend._parse_host_authority(host), frontend.HOST_MALFORMED, host)

    def test_invalid_ports_are_refused(self):
        for port in ("0", "65536", "99999", "123456", "-1", "+80", "8o", "8 0", "٨٠"):
            host = f"localhost:{port}"
            self.assertEqual(frontend._parse_host_authority(host), frontend.HOST_MALFORMED, host)

    def test_alternate_numeric_ip_encodings_are_never_allowed(self):
        # Alternate numeric IP notations (shortened, decimal, hex, leading-zero
        # octets) are never an exact loopback literal. The grammar's single
        # rule decides the code: a numeric-looking name that parses as a valid
        # hostname is FOREIGN, one outside the grammar is MALFORMED -- both
        # refuse the request before routing.
        for host in ("127.1", "2130706433", "0x7f000001", "127.0.0.01", "0177.0.0.1"):
            verdict = frontend._parse_host_authority(host)
            self.assertNotEqual(verdict, frontend.HOST_ALLOWED, host)
            self.assertIn(verdict, (frontend.HOST_FOREIGN, frontend.HOST_MALFORMED), host)


class TestTokenlessHostGuard(unittest.TestCase):
    """The tokenless Host trust boundary on a real ephemeral server (issue #178).

    With no WEBUI_TOKEN a foreign Host must not fetch the shell/data/thumbnail/
    metrics routes or reach POST routing (403, with no loader/writer call and
    no cookie); missing, duplicate or malformed Host authorities are 400
    (including HTTP/1.0 without Host); exact-loopback authorities keep the
    tokenless local workflow (reads/health 200, config writes still 401). With
    a token configured the guard is a no-op: legitimate non-loopback Hosts work
    with a valid bearer, and protected routes still fail without one.

    Duplicate/missing/malformed Hosts are sent with raw header control
    (``putrequest(skip_host=True)`` / a bare socket) -- never a client that
    silently repairs them.
    """

    def _start(self):
        server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server

    def _raw(self, server, method, path, host_values, body=None):
        """One request with verbatim Host control; returns (status, headers, body).

        ``host_values`` is the exact list of Host header values to send (empty
        list = no Host header at all). ``putrequest(skip_host=True)`` suppresses
        http.client's own Host so duplicates/missing/malformed values reach the
        server untouched.
        """
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        conn.putrequest(method, path, skip_host=True)
        for value in host_values:
            conn.putheader("Host", value)
        if body is not None:
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        status = resp.status
        data = resp.read()
        headers = {name.lower(): value for name, value in resp.getheaders()}
        conn.close()
        return status, headers, data

    def _raw_socket(self, server, payload):
        """One request over a bare socket (for HTTP/1.0, which http.client
        cannot express); returns the raw response bytes."""
        sock = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5)
        try:
            sock.sendall(payload)
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            sock.close()
        return b"".join(chunks)

    def _write_target(self):
        name = None
        with NamedTemporaryFile(suffix=".json", delete=False) as cfg:
            cfg.write(json.dumps({"vision_model": "old"}).encode("utf-8"))
            name = cfg.name
        self.addCleanup(os.unlink, name)
        return name

    # --- tokenless: foreign Host is refused before any loader/writer --------

    def test_foreign_host_cannot_fetch_any_route(self):
        server = self._start()
        loader = mock.Mock(return_value={"synthetic": ["shot-1.png"]})
        thumb = mock.Mock(return_value=None)
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(viewdata.DATA, "load_tags_index", loader),
            mock.patch.object(viewdata.DATA, "_thumb_path_for", thumb),
        ):
            for path in ("/", "/api/tags", "/metrics", "/thumb/shot-1.jpg", "/health"):
                status, headers, body = self._raw(server, "GET", path, ["attacker.example:8000"])
                self.assertEqual(status, 403, path)
                self.assertNotIn("synthetic", body.decode("utf-8"), path)
                self.assertNotIn("set-cookie", headers, path)
        loader.assert_not_called()
        thumb.assert_not_called()

    def test_foreign_host_cannot_reach_post_routing(self):
        # The guard precedes routing: even an unknown POST path is 403 (not
        # 404) under a foreign authority, and the writer is never reached.
        server = self._start()
        cfg = self._write_target()
        writer = mock.Mock()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(viewdata.DATA, "config_path", cfg),
            mock.patch.object(frontend.config_loader, "_write_config", writer),
        ):
            for path in ("/api/config", "/nope"):
                status, _, _ = self._raw(
                    server,
                    "POST",
                    path,
                    ["attacker.example:8000"],
                    body=json.dumps({"vision_model": "x"}).encode("utf-8"),
                )
                self.assertEqual(status, 403, path)
        writer.assert_not_called()
        with open(cfg, encoding="utf-8") as fh:
            self.assertEqual(json.loads(fh.read())["vision_model"], "old")

    def test_missing_host_is_400(self):
        server = self._start()
        loader = mock.Mock(return_value={"synthetic": ["shot-1.png"]})
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(viewdata.DATA, "load_tags_index", loader),
        ):
            status, _, _ = self._raw(server, "GET", "/api/tags", [])
        self.assertEqual(status, 400)
        loader.assert_not_called()

    def test_http10_without_host_is_400(self):
        # HTTP/1.0 does not require a Host, but the tokenless guard does: a
        # bare 1.0 request must be refused, not routed.
        server = self._start()
        response = self._raw_socket(server, b"GET /api/tags HTTP/1.0\r\n\r\n")
        status_line = response.split(b"\r\n", 1)[0]
        self.assertIn(b" 400 ", status_line)

    def test_duplicate_host_is_400(self):
        server = self._start()
        loader = mock.Mock(return_value={"synthetic": ["shot-1.png"]})
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(viewdata.DATA, "load_tags_index", loader),
        ):
            status, _, _ = self._raw(server, "GET", "/api/tags", ["localhost", "attacker.example"])
        self.assertEqual(status, 400)
        loader.assert_not_called()

    def test_malformed_host_is_400(self):
        server = self._start()
        loader = mock.Mock(return_value={"synthetic": ["shot-1.png"]})
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(viewdata.DATA, "load_tags_index", loader),
        ):
            for value in (
                "user@localhost",
                "localhost,evil.example",
                "local host",
                "localhost ",
                "*.localhost",
                "::1",
                "localhost:0",
            ):
                status, _, _ = self._raw(server, "GET", "/api/tags", [value])
                self.assertEqual(status, 400, value)
        loader.assert_not_called()

    # --- tokenless: the local workflow still works --------------------------

    def test_loopback_host_reads_still_work(self):
        server = self._start()
        port = server.server_address[1]
        loader = mock.Mock(return_value={"synthetic": ["shot-1.png"]})
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(viewdata.DATA, "load_tags_index", loader),
        ):
            for host in (f"127.0.0.1:{port}", "localhost", f"[::1]:{port}"):
                status, _, body = self._raw(server, "GET", "/api/tags", [host])
                self.assertEqual(status, 200, host)
                self.assertIn(b"synthetic", body, host)
            status, _, _ = self._raw(server, "GET", "/health", [f"127.0.0.1:{port}"])
            self.assertEqual(status, 200)
        self.assertGreaterEqual(loader.call_count, 3)

    def test_loopback_post_write_still_401_without_token(self):
        # The write surface stays disabled in tokenless mode for an allowed
        # Host authority -- the guard adds a boundary, it does not open one.
        server = self._start()
        cfg = self._write_target()
        writer = mock.Mock()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(viewdata.DATA, "config_path", cfg),
            mock.patch.object(frontend.config_loader, "_write_config", writer),
        ):
            status, _, _ = self._raw(
                server,
                "POST",
                "/api/config",
                [f"127.0.0.1:{server.server_address[1]}"],
                body=json.dumps({"vision_model": "x"}).encode("utf-8"),
            )
        self.assertEqual(status, 401)
        writer.assert_not_called()

    # --- token configured: the guard is a no-op, bearer policy stands -------

    def test_token_mode_allows_foreign_host_with_valid_bearer(self):
        # A token-configured deployment keeps its separate boundary: legitimate
        # non-loopback Host names stay usable with a valid bearer.
        server = self._start()
        loader = mock.Mock(return_value={"synthetic": ["shot-1.png"]})
        with (
            mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True),
            mock.patch.object(viewdata.DATA, "load_tags_index", loader),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.putrequest("GET", "/api/tags", skip_host=True)
            conn.putheader("Host", "webui.lan.example:8000")
            conn.putheader("Authorization", "Bearer s3cr3t")
            conn.endheaders()
            resp = conn.getresponse()
            status, data = resp.status, resp.read()
            conn.close()
        self.assertEqual(status, 200)
        self.assertIn(b"synthetic", data)
        loader.assert_called_once()

    def test_token_mode_foreign_host_still_needs_credentials(self):
        server = self._start()
        with (
            mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cr3t"}, clear=True),
            mock.patch.object(viewdata.DATA, "load_tags_index", mock.Mock()),
        ):
            # Missing credential -> 401 ...
            status, _, _ = self._raw(server, "GET", "/api/tags", ["webui.lan.example:8000"])
            self.assertEqual(status, 401)
            # ... and an invalid one likewise.
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.putrequest("GET", "/api/tags", skip_host=True)
            conn.putheader("Host", "webui.lan.example:8000")
            conn.putheader("Authorization", "Bearer wrong")
            conn.endheaders()
            resp = conn.getresponse()
            status = resp.status
            resp.read()
            conn.close()
        self.assertEqual(status, 401)


class TestArtifactLoaderLogging(unittest.TestCase):
    """The four artifact loaders must warn on unreadable/unparseable files (issue #148).

    A missing artifact (first run / layer not built) stays silent: only a
    FileNotFoundError is swallowed without a log line. Any other OSError, and a
    corrupt-but-present tags_index.json, must emit exactly one WARNING carrying
    the path and the reason, while the loaders still return their empty shapes.
    """

    EMPTY_TAGS = {"total_screenshots": 0, "unique_tags": 0, "top_tags": [], "edges": []}

    def setUp(self):
        self.cap = _Capture()
        self.cap.setLevel(logging.DEBUG)
        viewdata.log.addHandler(self.cap)
        self._old_level = viewdata.log.level
        viewdata.log.setLevel(logging.DEBUG)

    def tearDown(self):
        viewdata.log.setLevel(self._old_level)
        viewdata.log.removeHandler(self.cap)

    def _warnings(self):
        return [r for r in self.cap.records if r.levelno == logging.WARNING]

    @staticmethod
    def _data(tmp, env_config=None):
        data = viewdata.ViewData(env_config=env_config)
        data.annot_path = str(tmp / "annotations.jsonl")
        data.wiki_path = str(tmp / "wiki.ndjson")
        data.tags_path = str(tmp / "tags_index.json")
        return data

    @staticmethod
    def _env_config(tmp):
        return {
            "env_dir": tmp,
            "works": [{"name": "work1", "output": "jsonl", "result_file": "result.jsonl"}],
        }

    def test_missing_files_stay_silent(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            data = self._data(tmp, self._env_config(tmp))  # no artifact files exist
            self.assertEqual(data.load_work_results(), {"work1": {}})
            self.assertEqual(data.load_annotations(), {})
            self.assertEqual(data.load_wiki(), {})
            self.assertEqual(data.load_tags_index(), self.EMPTY_TAGS)
        self.assertEqual(self._warnings(), [], "a missing artifact must not warn")

    def test_unreadable_work_results_warns_with_path_and_reason(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "result.jsonl").mkdir()  # a directory where the artifact should be
            results = self._data(tmp, self._env_config(tmp)).load_work_results()
        self.assertEqual(results, {"work1": {}})
        self.assertEqual(len(self._warnings()), 1)
        self.assertIn("result.jsonl", self._warnings()[0].getMessage())

    def test_unreadable_annotations_warns(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "annotations.jsonl").mkdir()
            self.assertEqual(self._data(tmp).load_annotations(), {})
        self.assertEqual(len(self._warnings()), 1)
        self.assertIn("annotations.jsonl", self._warnings()[0].getMessage())

    def test_unreadable_wiki_warns(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "wiki.ndjson").mkdir()
            self.assertEqual(self._data(tmp).load_wiki(), {})
        self.assertEqual(len(self._warnings()), 1)
        self.assertIn("wiki.ndjson", self._warnings()[0].getMessage())

    def test_corrupt_tags_index_warns_but_empty_shape_returned(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "tags_index.json").write_text("{ this is not valid json", encoding="utf-8")
            self.assertEqual(self._data(tmp).load_tags_index(), self.EMPTY_TAGS)
        self.assertEqual(len(self._warnings()), 1)
        self.assertIn("tags_index.json", self._warnings()[0].getMessage())

    def test_readable_files_stay_silent(self):
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "result.jsonl").write_text(
                json.dumps({"source_key": "sk1", "value": 1}) + "\n", encoding="utf-8"
            )
            (tmp / "annotations.jsonl").write_text(
                json.dumps({"filename": "a.png", "text": "hi"}) + "\n", encoding="utf-8"
            )
            (tmp / "wiki.ndjson").write_text(
                json.dumps({"filename": "a.png", "sid": 1}) + "\n", encoding="utf-8"
            )
            (tmp / "tags_index.json").write_text(
                json.dumps({"total_screenshots": 1}), encoding="utf-8"
            )
            data = self._data(tmp, self._env_config(tmp))
            self.assertIn("sk1", data.load_work_results()["work1"])
            self.assertEqual(data.load_annotations()["a.png"]["text"], "hi")
            self.assertEqual(data.load_wiki()["a.png"]["sid"], 1)
            self.assertEqual(data.load_tags_index()["total_screenshots"], 1)
        self.assertEqual(self._warnings(), [], "healthy reads must not warn")


if __name__ == "__main__":
    unittest.main()

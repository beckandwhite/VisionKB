"""Operational-surface tests for frontend.py (issues #90/#91/#92).

The service must leave a levelled, time-stamped operational trail:
  * the request handler emits one bounded line per request (method + path + status);
  * health/liveness probes are routed to DEBUG so a tight poller never floods the log;
  * the startup banner is emitted via the logger, not `print`.

It must also expose a standard, scrapable metrics surface (issue #92): a
`GET /metrics` Prometheus text-exposition carrying a per-route request-duration
histogram and a per-work failed-task counter. Like the health probes it is
unauthenticated (a scraper must reach it), routed to DEBUG, and never raises --
degrading to an empty failed-task series when the tracker is absent.

And every response helper must carry the baseline browser-protection headers
(issue #141): X-Content-Type-Options, Referrer-Policy, and X-Frame-Options.

No Ollama or network dependency: a real ThreadingHTTPServer is bound to an ephemeral
port for the per-request tests, and the banner is exercised by running main() with
the server and config resolution mocked.
"""

import json
import logging
import os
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


class _Capture(logging.Handler):
    """A logging.Handler that records emitted records in memory."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


class TestRequestLogging(unittest.TestCase):
    """Handler.log_message must emit one bounded, levelled line per request."""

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
            mock.patch.object(frontend, "ENV_CONFIG", None),
            mock.patch.object(frontend, "TRACKER_PATH", None),
            mock.patch.object(frontend, "CONFIG_PATH", None),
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
    the INFO log, and must never raise -- degrading to an empty failed-task series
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
        self.assertIn("tasks_failed_total", body)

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
        # A missing tracker must not 500 the scrape -- the failed-task series degrades
        # to empty and the request-duration histogram is emitted regardless.
        server = self._start_server()
        with mock.patch.object(frontend, "TRACKER_PATH", None):
            status, body, _ = self._get_text(server, "/metrics")
        self.assertEqual(status, 200, "a missing tracker must not 500 the scrape")
        self.assertIn("http_request_duration_seconds", body)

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

    def test_count_failed_tasks_tallies_error_status_by_work(self):
        tasks = {
            "a": {"work_name": "work1", "status": "error", "last_error": "boom"},
            "b": {"work_name": "work1", "status": "error"},
            "c": {"work_name": "work2", "status": "error"},
            "d": {"work_name": "work1", "status": "finished"},
            "e": {"work_name": "work1", "status": "pending"},
        }
        self.assertEqual(frontend.count_failed_tasks(tasks), {"work1": 2, "work2": 1})

    def test_count_failed_tasks_ignores_non_dict_and_degrades_to_empty(self):
        # Non-dict values and an empty map must never raise; empty -> empty mapping
        # (the "empty series on tracker absence" degradation).
        self.assertEqual(frontend.count_failed_tasks({}), {})
        self.assertEqual(
            frontend.count_failed_tasks({"x": "not-a-dict"}),
            {},
        )
        self.assertEqual(frontend.count_failed_tasks({"x": {"status": "error"}}), {"unknown": 1})

    def test_render_metrics_degrades_to_empty_series_on_tracker_absence(self):
        # A tracker read that raises (here: an uninitialised path) degrades the
        # failed-task series to empty without raising.
        with mock.patch.object(frontend, "TRACKER_PATH", None):
            body = frontend.render_metrics().decode("utf-8")
        self.assertNotIn("tasks_failed_total{", body)
        self.assertIn("# TYPE tasks_failed_total counter", body)

    def test_render_metrics_emits_failed_tasks_from_task_map(self):
        tasks = {"a": {"work_name": "work1", "status": "error"}}
        body = frontend.render_metrics(tasks=tasks).decode("utf-8")
        self.assertIn('tasks_failed_total{work="work1"} 1', body)

    def test_route_label_bounded_and_prefixes_thumb(self):
        self.assertEqual(frontend._route_label("/api/overview?work=work1"), "/api/overview")
        self.assertEqual(frontend._route_label("/thumb/abc123.jpg"), "/thumb/")
        self.assertEqual(frontend._route_label(""), "-")
        self.assertEqual(frontend._route_label(None), "-")

    def test_thumb_path_confined_to_thumb_dir(self):
        # Issue #83 (CWE-22): ../ and absolute names must not escape THUMB_DIR.

        with TemporaryDirectory() as tmp:
            thumbs = Path(tmp) / "thumbs"
            thumbs.mkdir()
            (thumbs / "shot-1.jpg").write_bytes(b"jpg")
            (Path(tmp) / "secret.jpg").write_bytes(b"secret")
            with mock.patch.object(frontend, "THUMB_DIR", str(thumbs)):
                self.assertEqual(
                    frontend._thumb_path_for("shot-1.png"), os.path.abspath(thumbs / "shot-1.jpg")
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
                    self.assertIsNone(frontend._thumb_path_for(bad), bad)

    def test_metric_label_escapes_injection(self):
        # A crafted path with a quote / backslash / newline must be escaped so it
        # cannot break the Prometheus text format or inject a new exposition line.
        escaped = frontend._metric_label('a"b\\c\nd')
        self.assertNotIn("\n", escaped, "a newline must never inject a new exposition line")
        self.assertIn('\\"', escaped, "a double quote must be backslash-escaped")
        self.assertIn("\\\\", escaped, "a backslash must be escaped")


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
            mock.patch.object(frontend, "CONFIG_PATH", cfg),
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
            mock.patch.object(frontend, "CONFIG_PATH", cfg),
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
            mock.patch.object(frontend, "CONFIG_PATH", cfg),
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


class TestArtifactLoaderLogging(unittest.TestCase):
    """The four artifact loaders must warn on unreadable/unparseable files (issue #148).

    A missing artifact (first run / layer not built) stays silent: only a
    FileNotFoundError is swallowed without a log line. Any other OSError, and a
    corrupt-but-present tags_index.json, must emit exactly one WARNING carrying
    the path and the reason, while the loaders still return their empty shapes.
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

    def _warnings(self):
        return [r for r in self.cap.records if r.levelno == logging.WARNING]

    def _env_config(self, tmp):
        (tmp / "result.jsonl").write_text(
            json.dumps({"source_key": "sk1", "value": 1}) + "\n", encoding="utf-8"
        )
        return {
            "env_dir": tmp,
            "works": [{"name": "work1", "output": "jsonl", "result_file": "result.jsonl"}],
        }

    def test_missing_files_stay_silent(self):
        with (
            mock.patch.object(frontend, "ENV_CONFIG", None),
            mock.patch.object(frontend, "ANNOT_PATH", "/nonexistent/annotations.jsonl"),
            mock.patch.object(frontend, "WIKI_PATH", "/nonexistent/wiki.ndjson"),
            mock.patch.object(frontend, "TAGS_PATH", "/nonexistent/tags_index.json"),
        ):
            self.assertEqual(frontend.load_work_results(), {})
            self.assertEqual(frontend.load_annotations(), {})
            self.assertEqual(frontend.load_wiki(), {})
            self.assertEqual(frontend.load_tags_index(), {
                "total_screenshots": 0, "unique_tags": 0, "top_tags": [], "edges": []})
        self.assertEqual(self._warnings(), [], "a missing artifact must not warn")

    def test_unreadable_work_results_warns_with_path_and_reason(self):

        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "result.jsonl").mkdir()  # a directory where the artifact should be
            config = {
                "env_dir": tmp,
                "works": [{"name": "work1", "output": "jsonl", "result_file": "result.jsonl"}],
            }
            with mock.patch.object(frontend, "ENV_CONFIG", config):
                results = frontend.load_work_results()
        self.assertEqual(results, {"work1": {}})
        warnings = self._warnings()
        self.assertEqual(len(warnings), 1)
        message = warnings[0].getMessage()
        self.assertIn("result.jsonl", message)

    def test_unreadable_annotations_warns(self):

        with TemporaryDirectory() as tmp:
            annot = Path(tmp) / "annotations.jsonl"
            annot.mkdir()  # a directory where the artifact should be
            with mock.patch.object(frontend, "ANNOT_PATH", str(annot)):
                self.assertEqual(frontend.load_annotations(), {})
        self.assertEqual(len(self._warnings()), 1)
        self.assertIn("annotations.jsonl", self._warnings()[0].getMessage())

    def test_unreadable_wiki_warns(self):

        with TemporaryDirectory() as tmp:
            wiki = Path(tmp) / "wiki.ndjson"
            wiki.mkdir()
            with mock.patch.object(frontend, "WIKI_PATH", str(wiki)):
                self.assertEqual(frontend.load_wiki(), {})
        self.assertEqual(len(self._warnings()), 1)
        self.assertIn("wiki.ndjson", self._warnings()[0].getMessage())

    def test_corrupt_tags_index_warns_but_empty_shape_returned(self):
        with NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("{ this is not valid json")
            path = fh.name
        self.addCleanup(os.unlink, path)
        with mock.patch.object(frontend, "TAGS_PATH", path):
            result = frontend.load_tags_index()
        self.assertEqual(result, {"total_screenshots": 0, "unique_tags": 0, "top_tags": [], "edges": []})
        self.assertEqual(len(self._warnings()), 1)
        self.assertTrue("tags_index" in self._warnings()[0].getMessage() or "could not parse" in self._warnings()[0].getMessage())

    def test_readable_files_stay_silent(self):

        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "annotations.jsonl").write_text(
                json.dumps({"filename": "a.png", "text": "hi"}) + "\n", encoding="utf-8"
            )
            (tmp / "wiki.ndjson").write_text(
                json.dumps({"filename": "a.png", "sid": 1}) + "\n", encoding="utf-8"
            )
            tags = tmp / "tags_index.json"
            tags.write_text(json.dumps({"total_screenshots": 1}), encoding="utf-8")
            with (
                mock.patch.object(frontend, "ENV_CONFIG", self._env_config(tmp)),
                mock.patch.object(frontend, "ANNOT_PATH", str(tmp / "annotations.jsonl")),
                mock.patch.object(frontend, "WIKI_PATH", str(tmp / "wiki.ndjson")),
                mock.patch.object(frontend, "TAGS_PATH", str(tags)),
            ):
                self.assertIn("work1", frontend.load_work_results())
                self.assertEqual(frontend.load_annotations().get("a.png", {}).get("text"), "hi")
                self.assertEqual(frontend.load_wiki().get("a.png", {}).get("sid"), 1)
                self.assertEqual(frontend.load_tags_index()["total_screenshots"], 1)
        self.assertEqual(self._warnings(), [], "healthy reads must not warn")


if __name__ == "__main__":
    unittest.main()

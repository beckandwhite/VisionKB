"""Operational-logging tests for frontend.py (issue #91).

The service must leave a levelled, time-stamped operational trail:
  * the request handler emits one bounded line per request (method + path + status);
  * health/liveness probes are routed to DEBUG so a tight poller never floods the log;
  * the startup banner is emitted via the logger, not `print`.

No Ollama or network dependency: a real ThreadingHTTPServer is bound to an ephemeral
port for the per-request test, and the banner is exercised by running main() with the
server and config resolution mocked.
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
from tempfile import NamedTemporaryFile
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


if __name__ == "__main__":
    unittest.main()

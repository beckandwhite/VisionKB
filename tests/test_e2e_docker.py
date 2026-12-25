"""End-to-end test of the *dockerized* workflow (issue #69).

Drives the real `docker compose` stack -- both images built from the Dockerfiles,
the shipped docker-compose.yml, the bind mounts, the non-root user, the healthcheck
-- and checks the whole path: source image -> backend container -> shared workspace
-> frontend container -> HTTP.

Ollama is replaced by a tiny in-process fake on the host (reached from the
containers as ``host.docker.internal``), so the test is hermetic and needs neither
a GPU nor a model. It only needs Docker.

Opt-in: it builds images and starts containers, so it is skipped unless
``RUN_DOCKER_E2E=1`` is set (CI's self-hosted ``docker-e2e`` job sets it). It is
also skipped when Docker/compose is not usable and when pytest is missing, so the
plain ``unittest discover`` smoke job never runs it.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import pytest
except ModuleNotFoundError:
    raise unittest.SkipTest("pytest not installed") from None

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "fixture.jpg"
TOKEN = "e2e-" + uuid.uuid4().hex
FAKE_CAPTION = "a synthetic fixture image used by the docker e2e test"
FAKE_OCR_LINE = "FIXTURE-OCR-LINE"


def _docker_usable():
    if shutil.which("docker") is None:
        return False
    try:
        return (
            subprocess.run(
                ["docker", "compose", "version"], capture_output=True, timeout=30
            ).returncode
            == 0
            and subprocess.run(["docker", "info"], capture_output=True, timeout=60).returncode == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


if os.environ.get("RUN_DOCKER_E2E") != "1":
    raise unittest.SkipTest("set RUN_DOCKER_E2E=1 to run the docker e2e test")
if not _docker_usable():
    raise unittest.SkipTest("docker / docker compose not available")


class FakeOllama(ThreadingHTTPServer):
    """Answers /api/generate like Ollama's non-streaming vision endpoint."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("0.0.0.0", 0), _OllamaHandler)  # nosec B104 - containers must reach it
        self.generate_calls = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]


class _OllamaHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _reply(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply({"models": []} if self.path == "/api/tags" else {"error": "not found"}, 200)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        request = json.loads(self.rfile.read(length) or b"{}")
        if self.path != "/api/generate":
            self._reply({"error": "not found"}, 404)
            return
        self.server.generate_calls.append(request)
        # work2 asks for JSON ({"text": [...]}); work1 wants free text.
        if "Return JSON" in request.get("prompt", ""):
            answer = json.dumps({"text": [FAKE_OCR_LINE]})
        else:
            answer = FAKE_CAPTION
        self._reply({"response": answer, "eval_count": 10, "eval_duration": 1_000_000_000})


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Stack:
    """Thin wrapper over `docker compose` for one isolated, throwaway project."""

    def __init__(self, root, ollama_port, web_port):
        self.root = Path(root)
        self.images = self.root / "images"
        self.workspace = self.root / "workspace"
        self.web_port = web_port
        self.project = "vkbe2e" + uuid.uuid4().hex[:8]
        for directory in (self.images, self.workspace):
            directory.mkdir()
            # The containers run as an unprivileged user (issue #85) whose uid differs
            # from the host user's, so the bind-mounted dirs must be world-accessible.
            directory.chmod(0o777)
        shutil.copy(FIXTURE, self.images / "fixture.jpg")
        (self.images / "fixture.jpg").chmod(0o644)

        # Override only what a test must redirect: the workspace location (compose
        # hard-codes ./workspace) and a fast health interval so `up --wait` doesn't
        # sit through the 30s production cadence. Host routing (the
        # host.docker.internal alias) comes from the shipped docker-compose.yml,
        # not from here, so the E2E exercises the production path (issue #189).
        self.override = self.root / "override.yml"
        self.override.write_text(
            "services:\n"
            "  backend:\n"
            "    volumes:\n"
            f"      - {self.workspace}:/app/.workspace\n"
            "  frontend:\n"
            "    volumes:\n"
            f"      - {self.workspace}:/app/.workspace:ro\n"
            "    healthcheck:\n"
            "      interval: 2s\n"
            "      start_period: 0s\n"
        )
        self.env = {
            **os.environ,
            "SOURCE_IMAGES_DIR": str(self.images),
            "OLLAMA_BASE_URL": f"http://host.docker.internal:{ollama_port}",
            "WEBUI_TOKEN": TOKEN,
            "WEBUI_PUBLISH": f"127.0.0.1:{web_port}",
        }

    def compose(self, *args, check=True, timeout=900, env=None):
        cmd = [
            "docker",
            "compose",
            "-p",
            self.project,
            "-f",
            str(REPO_ROOT / "docker-compose.yml"),
            "-f",
            str(self.override),
            *args,
        ]
        result = subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"{' '.join(args)} exited {result.returncode}\n"
                f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
            )
        return result

    def get(self, path, token=TOKEN):
        """GET from the published frontend -> (status, content_type, body_bytes)."""
        request = urllib.request.Request(f"http://127.0.0.1:{self.web_port}{path}")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:  # nosec B310
                return response.status, response.headers.get("Content-Type"), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type"), exc.read()

    def get_json(self, path, token=TOKEN):
        status, _ctype, body = self.get(path, token)
        assert status == 200, f"GET {path} -> {status}: {body[:300]!r}"
        return json.loads(body)

    def down(self):
        self.compose("down", "--volumes", "--remove-orphans", "--timeout", "5", check=False)


@pytest.fixture(scope="module")
def ollama():
    server = FakeOllama()
    yield server
    server.shutdown()


@pytest.fixture(scope="module")
def stack(tmp_path_factory, ollama):
    root = tmp_path_factory.mktemp("docker-e2e")
    stk = Stack(root, ollama.port, _free_port())
    try:
        stk.compose("build")
        yield stk
    finally:
        stk.down()


@pytest.fixture(scope="module")
def pipeline_run(stack, ollama):
    """One backend container pass over the fixture image (ordering matters: the
    frontend tests below read what this run wrote into the shared workspace)."""
    result = stack.compose("run", "--rm", "--no-deps", "backend")
    return result


@pytest.fixture(scope="module")
def frontend_up(stack, pipeline_run):
    # --no-deps: the compose `depends_on: backend` would otherwise start the
    # run-to-completion backend as a restarting service.
    stack.compose("up", "-d", "--wait", "--wait-timeout", "90", "--no-deps", "frontend")
    return stack


def test_containers_run_as_non_root(stack):
    for service in ("backend", "frontend"):
        out = stack.compose("run", "--rm", "--no-deps", "--entrypoint", "id", service, "-u")
        assert out.stdout.strip().splitlines()[-1] != "0", f"{service} runs as root"


def test_backend_resolves_host_ollama_via_shipped_compose(stack, ollama):
    """The shipped docker-compose.yml alone gives the backend container a
    resolvable host.docker.internal alias -- the default OLLAMA_BASE_URL
    endpoint depends on it on both Docker Desktop and native Linux Docker
    (issue #189). No test-only host mapping is involved."""
    # The shipped service config renders the host-gateway mapping for the
    # backend (the separator's exact spelling varies across compose versions).
    rendered = subprocess.run(
        ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"), "config"],
        cwd=REPO_ROOT,
        env=stack.env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert rendered.returncode == 0, rendered.stderr
    assert re.search(r"host\.docker\.internal[:=]host-gateway", rendered.stdout), rendered.stdout

    # The backend container can actually resolve the alias and reach the fake
    # host Ollama through it, using only the shipped routing.
    script = (
        "import socket, sys, urllib.request\n"
        "ip = socket.gethostbyname('host.docker.internal')\n"
        "print('resolved host.docker.internal ->', ip)\n"
        f"status = urllib.request.urlopen("
        f"'http://host.docker.internal:{ollama.port}/api/tags', timeout=5).status\n"
        "print('fake ollama status ->', status)\n"
        "sys.exit(0 if status == 200 else 1)\n"
    )
    probe = stack.compose(
        "run", "--rm", "--no-deps", "--entrypoint", "python", "backend", "-c", script
    )
    assert "resolved host.docker.internal ->" in probe.stdout
    assert "fake ollama status -> 200" in probe.stdout


def test_backend_container_processes_image_end_to_end(stack, pipeline_run, ollama):
    # The runner's trail is levelled logging (issue #147), which the default
    # handler writes to stderr; check both streams so the summary is found
    # whichever one carries it.
    output = pipeline_run.stdout + pipeline_run.stderr
    assert "Done." in output, output

    # The pipeline reached the (fake) Ollama over host.docker.internal with the image
    # attached, for both enabled vision works.
    assert len(ollama.generate_calls) >= 2
    assert all(call.get("images") for call in ollama.generate_calls)

    work1 = (stack.workspace / "work1_generic.jsonl").read_text().splitlines()
    rec1 = [json.loads(line) for line in work1 if line.strip()]
    assert len(rec1) == 1
    assert rec1[0]["source_key"].endswith("fixture.jpg")
    assert rec1[0]["output"] == {"answer": FAKE_CAPTION}

    work2 = (stack.workspace / "work2_ocr.jsonl").read_text().splitlines()
    assert json.loads(work2[0])["output"] == {"text": [FAKE_OCR_LINE]}

    # work4 needs Pillow(+heif) from the locked requirements baked into the image.
    thumb = stack.workspace / "thumbnails" / "fixture.jpg"
    assert thumb.is_file() and thumb.stat().st_size > 0

    # Source images are mounted read-only: the pipeline must not have written into them.
    assert sorted(p.name for p in stack.images.iterdir()) == ["fixture.jpg"]


def test_second_backend_pass_is_idempotent(stack, pipeline_run, ollama):
    calls_before = len(ollama.generate_calls)
    again = stack.compose("run", "--rm", "--no-deps", "backend")
    output = again.stdout + again.stderr
    assert "0 task(s)" in output, output
    assert len(ollama.generate_calls) == calls_before


def test_frontend_container_is_healthy_and_serves_the_app(frontend_up):
    # `up --wait` already required the shipped HEALTHCHECK command to pass in-container.
    status, _ctype, body = frontend_up.get("/health", token=None)
    assert status == 200 and json.loads(body)["status"] == "ok"

    status, ctype, body = frontend_up.get("/", token=None)
    assert status == 200 and ctype.startswith("text/html")
    # Every static asset index.html references must have been COPY'd into the image.
    for asset in ("app.js", "style.css", "tagforge.js", "telemetry.js", "feedback.js", "setup.js"):
        status, _ctype, body = frontend_up.get("/" + asset, token=None)
        assert status == 200 and body, f"/{asset} missing from the frontend image"


def test_frontend_data_routes_require_the_token(frontend_up):
    for path in ("/api/overview", "/api/timeline", "/thumb/fixture.jpg"):
        status, _ctype, _body = frontend_up.get(path, token=None)
        assert status == 401, f"{path} served without a token (got {status})"
        status, _ctype, _body = frontend_up.get(path, token="wrong-token")
        assert status == 401, f"{path} accepted a bad token (got {status})"


def test_frontend_shows_what_the_backend_container_produced(frontend_up):
    overview = frontend_up.get_json("/api/overview")
    assert overview, "empty overview"

    timeline = frontend_up.get_json("/api/timeline")
    rows = timeline["rows"] if isinstance(timeline, dict) else timeline
    assert len(rows) == 1, rows
    assert "fixture.jpg" in json.dumps(rows[0])
    assert FAKE_CAPTION in json.dumps(rows[0])


def test_frontend_serves_thumbnail_and_confines_thumb_path(frontend_up):
    status, ctype, body = frontend_up.get("/thumb/fixture.jpg")
    assert status == 200 and ctype == "image/jpeg"
    assert body[:3] == b"\xff\xd8\xff", "not a JPEG"

    for evil in ("/thumb/../config.json", "/thumb/..%2Fconfig.json", "/thumb/%2e%2e/config.json"):
        status, _ctype, body = frontend_up.get(evil)
        assert status in (400, 403, 404), f"{evil} -> {status}"
        assert b"ollama_base" not in body


def test_frontend_refuses_to_start_without_token(stack):
    """The container binds 0.0.0.0, so with no WEBUI_TOKEN it must exit, not serve."""
    env = {**stack.env, "WEBUI_TOKEN": ""}
    result = stack.compose(
        "run", "--rm", "--no-deps", "frontend", check=False, env=env, timeout=120
    )
    assert result.returncode != 0
    assert "WEBUI_TOKEN" in (result.stdout + result.stderr)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

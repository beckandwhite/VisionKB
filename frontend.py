#!/usr/bin/env python3
"""
WebUI backend for the screenshot knowledgebase (stdlib only, Python 3.11-safe).

Serves a single-page viewer over the pipeline artifacts. All source files are
re-parsed *fresh per request* so the UI tracks a live pipeline run without a
restart. Primarily read-only; the single write route (POST /api/config) saves
editable config fields to the resolved config.json (restart required to apply
changes).

Access control (issue #81, CWE-306 + CWE-918): the service serves screenshot-
derived personal data (captions, OCR, entities, full-res image bytes) and a
config-write surface that can redirect the vision pipeline (SSRF/data exfil).
A shared secret gates the data and write routes:
  * WEBUI_TOKEN is the operator's shared secret (from the environment).
  * When set, every /api/* and /thumb/* route -- and POST /api/config -- requires
    a matching credential: an ``Authorization: Bearer <token>`` header OR a
    signed ``WEBUI_SESSION`` cookie (hmac-sha256 over the token, stdlib only).
  * When unset, the service is loopback-only by construction (main() refuses a
    non-loopback bind) and the write surface is disabled (POST /api/config -> 401),
    so a bare start can neither be exposed nor reconfigured. In addition every
    request's Host authority is validated as an exact loopback literal before any
    routing (issue #178, CWE-346): a hostname that merely *resolves* to loopback
    -- the DNS-rebinding setup -- cannot address the server under the attacker's
    origin and read screenshot-derived data as "same-origin". Missing, duplicate
    or malformed Host authorities are refused with 400; syntactically valid
    non-loopback hosts with 403, before any loader runs or cookie is issued.
Health/liveness probes stay unauthenticated in every case (an orchestrator must
be able to poll them; a 401 would read as "unhealthy"); in tokenless mode they
still carry the Host guard above, which a loopback probe passes.

Telemetry and per-file progress now live in the shared tracker (_tracker.json);
this server reconstructs telemetry rows from it via tracker.telemetry_from_tracker().

Endpoints:
    GET /                          -> index.html
    GET /app.js / /style.css      -> static assets
    GET /health                   -> liveness probe: {"status": "ok", "version": <sha>};
                                     also answered at /ready, /ping, /alive and the
                                     /healthz-style aliases. Never raises; 200 even when
                                     the tracker/config artifacts are absent.
    GET /api/overview              -> backlog status + ETA (remaining + speed window)
    GET /api/timeline             -> merged rows (annotations x tracker x wiki),
                                     newest first, capped with has_more
    GET /api/record?filename=     -> full untruncated record for one row
    GET /api/tags                 -> passthrough of the environment's tags_index.json
    GET /api/config               -> redacted active config as JSON object
    POST /api/config              -> validate and save editable config fields
    GET /api/telemetry            -> reconstructed telemetry rows (from the tracker)
    GET /api/logs                  -> error tasks newest-first
                                     {filename, work_name, last_error, last_error_at}
    GET /metrics                   -> Prometheus text-exposition (issue #92): a
                                      per-route http_request_duration_seconds
                                      histogram + a per-work tasks_failed_total
                                      counter. Unauthenticated; never raises.
    GET /thumb/<file>             -> 320px thumbnail; ?original=1 -> full-res original

Usage:
    python3 frontend.py
    python3 frontend.py --port 8000 --open
"""

import argparse
import contextlib
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import subprocess  # nosec B404
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

UTC = timezone.utc

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import config_loader  # noqa: E402
import viewdata  # noqa: E402

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = SCRIPT_DIR

# The data/view-model layer (loaders, timeline/overview builders) lives in
# viewdata.py (issue #143, SRP); main() resolves the environment and installs
# a viewdata.ViewData there. This module keeps routing, auth, metrics and the
# config-write surface.
MAX_POST_BODY = 65536  # 64 KB — ample for a config JSON

# ---------------------------------------------------------------------------
# Access control (issue #81): a shared-secret gate for the data + write routes.
# The runtime stays stdlib-only (DECISIONS #35), so the session cookie is an
# hmac-sha256 signature over the token rather than a third-party crypto lib.
# The secret itself is read from the WEBUI_TOKEN environment variable (see
# _active_token); no secret string is stored in this module.
# ---------------------------------------------------------------------------
SESSION_COOKIE_NAME = "WEBUI_SESSION"
SESSION_SALT = b"visionkb-webui-session-v1"

# SSRF / data-exfil defense (CWE-918): ollama_base is the endpoint the vision
# pipeline base64-ships every image to on its next run, so a reconfigured value
# is an exfiltration channel. Restrict it to loopback / private-LAN / link-local
# and the documented Docker host; anything else (e.g. a public endpoint) is refused.
_ALLOWED_OLLAMA_HOSTS = frozenset({"localhost", "host.docker.internal", "host"})

# source_dir is the folder the pipeline reads screenshots from. A reconfigured
# value could point it at arbitrary folders, so refuse the filesystem root and the
# system-critical trees (the guard is OS-agnostic: on non-Unix platforms the
# Unix-only names simply never match, so no legitimate path is rejected).
_FORBIDDEN_SOURCE_ROOTS = frozenset(
    {
        os.sep,
        os.sep + "etc",
        os.sep + "usr",
        os.sep + "bin",
        os.sep + "sbin",
        os.sep + "System",
        os.sep + "Library",
        os.sep + "private",
        os.sep + "var",
        os.sep + "boot",
        os.sep + "proc",
        os.sep + "sys",
        os.sep + "dev",
    }
)

# Operational logger for the service itself. The stdlib http.server request log is
# muted by default (see Handler.log_message below); we un-mute it here and route the
# startup banner through it so a long-running service leaves a levelled, time-stamped
# trail an operator can grep. `logging` is in the stdlib, so this adds no dependency
# (DECISIONS.md #35: the runtime stays stdlib-only).
log = logging.getLogger("frontend")

# Liveness/health probes (issue #90). A server that is up but has no tracker or
# config data is still "healthy", so the /health route is a *pure liveness* check:
# it returns 200 even when the pipeline artifacts are absent and must never raise.
# These are also exactly the paths an orchestrator polls in a tight loop, so their
# *successful* request-log lines are routed to DEBUG (see Handler.log_message) to
# avoid flooding the operational trail; a failed probe still logs at WARNING/ERROR
# by status (issue #185). The route and the quiet-logging set share this single
# source of truth, so every polled path is one that answers 200 -- never a silent 404.
HEALTH_PROBE_PATHS = frozenset(
    {
        "/health",
        "/healthz",
        "/_health",
        "/health-check",
        "/ready",
        "/readyz",
        "/ping",
        "/alive",
    }
)

# ---------------------------------------------------------------------------
# Minimal metrics surface (issue #92).
#
# The pipeline already records per-task timing + error counts in _tracker.json
# (surfaced via GET /api/telemetry and GET /api/logs), but nothing is exposed in a
# *standard, scrapable* form. To complete the health (#90) + logs (#91) + metrics
# (#92) observability trio without taking on a metrics library -- the runtime stays
# stdlib-only per DECISIONS #35 / #33 -- this exposes a tiny GET /metrics
# text-exposition endpoint (Prometheus format) carrying exactly the two series the
# issue asks for:
#   * http_request_duration_seconds -- a per-route histogram accumulated in process.
#     This is the one signal the tracker does NOT carry: per-request latency, as
#     distinct from per-task latency.
#   * tasks_failed_total -- a counter derived from the tracker's "error"-status
#     tasks (the durable failed-task tally load_logs() surfaces).
# The surface must *never* raise and must degrade to an empty failed-task series
# when the tracker is absent, so a scrape never reads 500 (an orchestrator would
# read a 500 as "down"). It is unauthenticated, like the health probes, so a
# scraper can reach it without a token.
# ---------------------------------------------------------------------------
METRICS_PATH = "/metrics"

# Standard Prometheus histogram boundaries (seconds), ascending; +Inf is emitted
# separately as the unbounded bucket.
METRICS_HISTOGRAM_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

# The ThreadingHTTPServer serves each request on its own thread, so the in-process
# histogram is guarded by a lock.
_metrics_lock = threading.Lock()
# bounded route label -> {"sum": float, "count": int, "buckets": [cumulative count
# per boundary]}. The label vocabulary is finite (issue #179): see ROUTE_LABELS,
# assembled near STATIC_ASSETS below because it must track the router's real paths.
_request_histogram = {}


def _route_label(raw_path):
    """A bounded, stable route label for the request-duration histogram.

    The service has a finite router, so the label vocabulary is finite (issue
    #179, CWE-400): the known API/shell/static/health/metrics paths are labelled
    as-is, the /thumb/ route carries a per-file tail that would blow up label
    cardinality so it collapses to its /thumb/ prefix, every other path
    collapses to "/unknown", and a blank or malformed target collapses to "-" so
    a bad request still lands in a bounded label rather than escaping the series.
    Arbitrary attacker-supplied text never becomes a histogram key.
    """
    if not raw_path:
        return "-"
    path = str(raw_path).split("?", 1)[0]
    if not path.startswith("/"):
        # Not an origin-form request target (absolute-form URI, a bare "*", ...):
        # malformed for this server, so it collapses to the bounded "-" label.
        return "-"
    if path.startswith("/thumb/"):
        return "/thumb/"
    if path in ROUTE_LABELS:
        return path
    return "/unknown"


def _metric_label(value):
    """Escape a label value for the Prometheus text format (no injection)."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def record_request_duration(route, seconds):
    """Accumulate one request-duration observation into the per-route histogram.

    Thread-safe. A non-finite or negative duration is ignored so a clock skew or a
    bad read can never poison the series. The route is canonicalised through
    :func:`_route_label` before it is stored (issue #179), so direct callers
    cannot bypass the bounded label vocabulary with an arbitrary path.
    """
    if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
        return
    route = _route_label(route)
    with _metrics_lock:
        entry = _request_histogram.get(route)
        if entry is None:
            entry = {"sum": 0.0, "count": 0, "buckets": [0] * len(METRICS_HISTOGRAM_BUCKETS)}
            _request_histogram[route] = entry
        entry["sum"] += float(seconds)
        entry["count"] += 1
        # Buckets are cumulative: boundary i counts every observation <= boundary
        # i. The boundaries ascend, so a single observation qualifies every larger
        # boundary; never stop at an early boundary the observation exceeds, or a
        # slow request would land in no finite bucket at all (issue #181).
        for i, boundary in enumerate(METRICS_HISTOGRAM_BUCKETS):
            if seconds <= boundary:
                entry["buckets"][i] += 1


def count_failed_tasks(tasks):
    """Tally failed tasks by work_name from the tracker's task map.

    A task counts as failed when its status is ``"error"`` -- the state
    :func:`tracker.fail_task` sets -- which is exactly the view ``load_logs``
    surfaces. An absent or empty tracker yields an empty mapping (the empty-series
    degradation the issue requires), never an error; non-dict task values are
    skipped defensively.
    """
    counts = {}
    for task in tasks.values():
        if not isinstance(task, dict) or task.get("status") != "error":
            continue
        work = task.get("work_name") or "unknown"
        counts[work] = counts.get(work, 0) + 1
    return counts


def _fmt_le(boundary):
    """Format a finite histogram boundary for the ``le`` label (e.g. 1.0 -> "1")."""
    return f"{boundary:g}"


def render_metrics(tasks=None):
    """Render the metrics surface as Prometheus text-exposition bytes.

    Emits the two series the issue requires -- a per-route
    ``http_request_duration_seconds`` histogram and a per-work ``tasks_failed_total``
    counter -- in the Prometheus text format, so any scraper can collect them.

    ``tasks`` is the tracker's task map (a test may pass a fixed one); when omitted
    the live tracker is read via :func:`load_tracker`. The surface must *never*
    raise: a failure reading the tracker degrades the failed-task series to empty
    (the "empty series on tracker absence" the issue requires), while the in-process
    request-duration histogram is emitted regardless.
    """
    lines = [
        "# HELP http_request_duration_seconds Request-handling duration (seconds), by route.",
        "# TYPE http_request_duration_seconds histogram",
    ]
    with _metrics_lock:
        snapshot = {
            route: dict(entry, buckets=list(entry["buckets"]))
            for route, entry in _request_histogram.items()
        }
    for route in sorted(snapshot):
        entry = snapshot[route]
        label = _metric_label(route)
        for boundary, count in zip(METRICS_HISTOGRAM_BUCKETS, entry["buckets"]):
            lines.append(
                f'http_request_duration_seconds_bucket{{le="{_fmt_le(boundary)}",'
                f'route="{label}"}} {count}'
            )
        total = entry["count"]
        lines.append(f'http_request_duration_seconds_bucket{{le="Inf",route="{label}"}} {total}')
        lines.append(f'http_request_duration_seconds_sum{{route="{label}"}} {entry["sum"]:g}')
        lines.append(f'http_request_duration_seconds_count{{route="{label}"}} {total}')

    lines.append("# HELP tasks_failed_total Tasks currently in the 'error' state, by work.")
    lines.append("# TYPE tasks_failed_total counter")
    failed = {}
    try:
        if tasks is None:
            _, tasks, _ = viewdata.DATA.load_tracker()
        failed = count_failed_tasks(tasks or {})
    except Exception:  # the metrics surface must never raise; see the docstring
        # A tracker-read failure (e.g. an uninitialised path) degrades the failed-task
        # series to empty rather than 500ing the scrape.
        log.debug("metrics: failed-task series degraded to empty", exc_info=True)
    for work in sorted(failed):
        lines.append(f'tasks_failed_total{{work="{work}"}} {failed[work]}')

    return ("\n".join(lines) + "\n").encode("utf-8")


@functools.lru_cache(maxsize=1)
def _git_sha():
    """Return the commit id for the health response, resolved once and cached.

    Liveness, not readiness: this must never raise and must not touch the
    tracker/config artifacts (a server that is up but has no data is still
    healthy). Resolution order:
      1. an operator-supplied ``GIT_SHA`` (set at image build time or by the host);
      2. ``git rev-parse HEAD`` in the checkout;
      3. ``"unknown"`` -- e.g. the frontend image, which copies the source without
         ``.git``.
    Cached so a tight probe loop never re-spawns git per request.
    """
    env_sha = os.environ.get("GIT_SHA")
    if env_sha:
        return env_sha
    try:
        # Fixed command, list argv, shell=False, no untrusted input: a safe,
        # accepted finding under the DECISIONS #30 "annotate, don't broadly
        # suppress" convention (cf. the B310 annotation in work_common.py).
        proc = subprocess.run(  # nosec B603 B607
            ["git", "rev-parse", "HEAD"],
            cwd=SCRIPT_DIR,
            shell=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        # git absent, not a checkout, or the call timed out: liveness still stands.
        pass
    return "unknown"


def _json_safe(v):
    """Recursively convert non-JSON-serialisable values (Path, etc.) to strings."""
    if isinstance(v, os.PathLike):
        return str(v)
    if isinstance(v, dict):
        return {k: _json_safe(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_json_safe(item) for item in v]
    return v


def _query_float(qs, key):
    value = qs.get(key, [None])[0]
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _backup_and_prune(config_path):
    """Copy config_path to a timestamped .bak then prune to the 5 newest backups."""
    path = Path(config_path)
    if not path.is_file():
        return
    ts = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    bak = path.parent / (path.name + "." + ts + ".bak")
    with open(path, "rb") as src:
        bak.write_bytes(src.read())
    baks = sorted(path.parent.glob(path.name + ".*.bak"), key=lambda p: p.stat().st_mtime)
    for old_bak in baks[:-5]:
        old_bak.unlink()


def _redact_config():
    """Return a JSON-safe, redacted copy of the active environment config.

    - Keys whose name contains 'key', 'token', or 'secret' are replaced with '***'.
    - TAG_LIST is replaced with a count string to avoid sending thousands of tags.
    - Path objects are serialised as strings.
    """
    env_config = viewdata.DATA.env_config
    if not env_config:
        return {}
    secret_substrings = ("key", "token", "secret")
    out = {}
    for k, v in env_config.items():
        if any(s in k.lower() for s in secret_substrings):
            out[k] = "***"
        elif k == "TAG_LIST":
            tag_count = len(str(v).split()) if v else 0
            out[k] = f"<{tag_count} tags>"
        else:
            out[k] = _json_safe(v)
    return out


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

_JS = "application/javascript; charset=utf-8"
# Whitelist of static assets index.html loads, mapped to their content type.
# Every <script>/<link> referenced by index.html must appear here or the tab
# that depends on it renders empty.
STATIC_ASSETS = {
    "/style.css": "text/css; charset=utf-8",
    "/app.js": _JS,
    "/tagforge.js": _JS,
    "/telemetry.js": _JS,
    "/setup.js": _JS,
    "/feedback.js": _JS,
}

# ---------------------------------------------------------------------------
# Bounded histogram route vocabulary (issue #179, CWE-400).
#
# The router serves a finite set of paths, so the request-duration histogram's
# label vocabulary is finite too: the known API/shell/static/health/metrics
# paths keep their literal labels, /thumb/* collapses to /thumb/ (its per-file
# tail would be unbounded), every other path collapses to /unknown, and an
# absent or malformed request target collapses to "-". The sets are derived
# from the same constants the router dispatches on, so the vocabulary tracks
# the router. Canonicalisation is applied inside record_request_duration
# itself, so arbitrary attacker-supplied text can never allocate a permanent
# histogram key or inflate a /metrics scrape -- not even via a direct call.
# ---------------------------------------------------------------------------
_API_ROUTE_PATHS = frozenset(
    {
        "/api/config",
        "/api/logs",
        "/api/overview",
        "/api/record",
        "/api/tags",
        "/api/telemetry",
        "/api/timeline",
        "/api/works",
    }
)

# Every key the request-duration histogram can ever hold.
ROUTE_LABELS = (
    HEALTH_PROBE_PATHS
    | frozenset({METRICS_PATH, "/", "/index.html"})
    | frozenset(STATIC_ASSETS)
    | _API_ROUTE_PATHS
    | frozenset({"/thumb/", "/unknown", "-"})
)


# ---------------------------------------------------------------------------
# Access control (issue #81): the shared-secret gate + config hardening.
# ---------------------------------------------------------------------------


def _active_token():
    """The configured shared secret, or ``None`` when an unauthenticated start is allowed.

    Read from the ``WEBUI_TOKEN`` environment variable (stable for the run; a
    restart re-reads it). An empty string is treated as unset, which disables the
    write surface and permits a loopback-only bind.
    """
    return os.environ.get("WEBUI_TOKEN") or None


def _session_signature(token):
    """Constant-time-safe hmac-sha256 signature used for the session cookie."""
    return hmac.new(token.encode("utf-8"), SESSION_SALT, hashlib.sha256).hexdigest()


def _host_is_loopback_only(host):
    """True when binding ``host`` reaches only the local machine.

    A non-loopback bind (a bind-all sentinel, a specific remote IP, or any
    non-literal hostname) exposes the service on the network and therefore
    requires a shared secret -- see the bind policy in ``main()``. Non-literal
    hostnames are treated as exposed (fail closed) rather than loopback. Bind-all
    sentinels are not loopback (``ipaddress`` classifies them as such), so they
    fall through to the ``False`` path.
    """
    h = (host or "").strip().lower()
    if h in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _validate_ollama_base(value):
    """Return an error string if ``value`` is not a loopback/LAN Ollama URL, else ``None``.

    ``ollama_base`` is the endpoint the vision pipeline POSTs every (base64) image
    to on its next run, so a malicious value is a data-exfiltration channel
    (CWE-918). Only loopback, private-LAN, link-local, and the documented Docker
    host are permitted; a public endpoint or unresolvable hostname is refused.
    """
    if not isinstance(value, str) or not value.strip():
        return "ollama_base must be a non-empty URL string"
    try:
        parsed = urlparse(value)
    except (ValueError, TypeError):
        return "ollama_base is not a valid URL"
    if parsed.scheme not in ("http", "https"):
        return "ollama_base must be an http(s) URL"
    host = (parsed.hostname or "").lower()
    if not host:
        return "ollama_base must include a host"
    if host in _ALLOWED_OLLAMA_HOSTS:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return f"ollama_base host {host!r} is not in the loopback/LAN allowlist"
    if ip.is_loopback or ip.is_private or ip.is_link_local:
        return None
    return f"ollama_base host {host!r} is not in the loopback/LAN allowlist"


def _validate_source_dir(paths):
    """Return an error string if any ``source_dir`` entry is out of bounds, else ``None``.

    A reconfigured ``source_dir`` could point the pipeline at arbitrary folders, so
    refuse the filesystem root and the system-critical trees. The check is OS-
    agnostic: the forbidden names are the platform's own top-level system trees, so
    a legitimate operator data path (``~/screenshots``, ``/data/...``) is never
    rejected.
    """
    if not isinstance(paths, list):
        return "source_dir must be a list of strings"
    for p in paths:
        if not isinstance(p, str) or not p.strip():
            return "source_dir entries must be non-empty strings"
        abspath = os.path.abspath(os.path.expanduser(p))
        if abspath == os.sep:
            return "source_dir must not be the filesystem root"
        top = abspath.split(os.sep, 2)[1] if len(abspath.split(os.sep, 2)) > 1 else ""
        if top and os.path.join(os.sep, top) in _FORBIDDEN_SOURCE_ROOTS:
            return f"source_dir entry {p!r} is out of bounds (system-critical root)"
    return None


# ---------------------------------------------------------------------------
# Tokenless Host trust boundary (issue #178, CWE-346).
#
# Without a WEBUI_TOKEN the loopback bind is the only network boundary, so the
# request's Host authority is validated -- strictly, and with no DNS resolution
# -- before a single route runs. An attacker-controlled hostname that merely
# *resolves* to loopback (the DNS-rebinding setup) could otherwise address the
# server under the attacker's origin and read screenshot-derived data as
# "same-origin". The grammar accepts exactly three authority forms, each with
# an optional decimal port (1-65535):
#   * the name ``localhost`` (case-insensitive exact match -- no suffixes,
#     wildcards or subdomains);
#   * a dotted-quad IPv4 literal in 127.0.0.0/8, octets without leading zeros
#     (leading-zero octets are an alternate/ambiguous encoding and refused);
#   * a bracketed IPv6 literal that is the loopback address ``::1`` (no zone
#     IDs; an unbracketed IPv6 literal is never a valid authority).
# The grammar is the single source of validity: anything outside it is
# malformed (400 -- empty, userinfo, commas, whitespace, URL paths, wildcards,
# zone IDs, alternate numeric IP encodings, invalid ports, ...); anything
# inside it that is not an exact loopback literal is foreign (403). Both are
# refused before any loader runs or a cookie is issued.
# ---------------------------------------------------------------------------

HOST_ALLOWED = "allow"
HOST_FOREIGN = "foreign"
HOST_MALFORMED = "malformed"

# One hostname label per RFC 1123: letters/digits/hyphen, never starting or
# ending with a hyphen, at most 63 characters; a host name is at most 127
# dot-separated labels, 253 characters total.
_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME_RE = re.compile(_HOST_LABEL + r"(?:\." + _HOST_LABEL + r")*")
_HOSTNAME_MAX_LEN = 253

# One IPv4 dotted-quad octet: 0-255 with no leading zeros.
_IPV4_OCTET_RE = re.compile(r"0|[1-9][0-9]{0,2}")

# The one accepted bracketed IPv6 authority: the loopback address ::1 itself
# (any textual form that normalises to it; IPv4-mapped forms are not it).
_IPV6_LOOPBACK = ipaddress.IPv6Address("::1")


def _is_valid_port(port):
    """True when ``port`` is a valid decimal port: 1-5 ASCII digits, 1-65535.

    The explicit ASCII-digit check (rather than ``str.isdigit``) refuses
    Unicode digits, and the length cap keeps ``int()`` off multi-thousand-digit
    strings (Python 3.11+ limits those).
    """
    if not port or len(port) > 5:
        return False
    if not all("0" <= c <= "9" for c in port):
        return False
    return 1 <= int(port) <= 65535


def _parse_host_authority(raw):
    """Classify one Host header authority strictly, without DNS.

    Returns :data:`HOST_ALLOWED` for an exact loopback authority (``localhost``,
    an IPv4 literal in 127.0.0.0/8, or bracketed IPv6 ``::1``, each with an
    optional valid port), :data:`HOST_FOREIGN` for a syntactically valid
    non-loopback authority, or :data:`HOST_MALFORMED` for anything outside the
    grammar (see the banner above for the full refusal list). Pure function:
    no sockets, no DNS, no state.
    """
    if not isinstance(raw, str) or not raw:
        return HOST_MALFORMED

    if raw.startswith("["):
        # Bracketed IPv6 literal: "[addr]" or "[addr]:port". Nothing may follow
        # the closing bracket except a port; a zone ID (%...) is refused before
        # parsing (ipaddress accepts scope IDs on 3.9+, which would otherwise
        # let "[::1%eth0]" through as loopback).
        close = raw.find("]")
        if close < 0:
            return HOST_MALFORMED
        hostpart, rest = raw[1:close], raw[close + 1 :]
        if rest and (not rest.startswith(":") or not _is_valid_port(rest[1:])):
            return HOST_MALFORMED
        if not hostpart or "%" in hostpart:
            return HOST_MALFORMED
        try:
            addr = ipaddress.IPv6Address(hostpart)
        except ValueError:
            return HOST_MALFORMED
        # Exact ::1 (any textual form that normalises to it) -- compared by
        # value, not by is_loopback: 3.9 classifies the IPv4-mapped
        # ::ffff:127.0.0.1 as non-loopback while 3.15 calls it loopback, and
        # the guard must not depend on the interpreter version.
        return HOST_ALLOWED if addr == _IPV6_LOOPBACK else HOST_FOREIGN

    # Unbracketed: "host" or "host:port". A bare IPv6 literal is never a valid
    # authority (its colons are ambiguous), so any colon must introduce the
    # port; a second colon or an invalid port is malformed.
    hostpart, sep, port = raw.partition(":")
    if sep and not _is_valid_port(port):
        return HOST_MALFORMED
    if not hostpart:
        return HOST_MALFORMED

    octets = hostpart.split(".")
    if len(octets) == 4 and all(_IPV4_OCTET_RE.fullmatch(o) for o in octets):
        # Dotted-quad IPv4 literal: the shape is valid; check the values and
        # the 127.0.0.0/8 loopback range. An out-of-range octet means the
        # literal is not a valid IPv4 address at all -> malformed.
        if any(int(o) > 255 for o in octets):
            return HOST_MALFORMED
        return HOST_ALLOWED if octets[0] == "127" else HOST_FOREIGN

    if len(hostpart) <= _HOSTNAME_MAX_LEN and _HOSTNAME_RE.fullmatch(hostpart):
        # A syntactically valid hostname: allowed only as the exact name
        # "localhost" (case-insensitive); every other name is foreign.
        return HOST_ALLOWED if hostpart.lower() == "localhost" else HOST_FOREIGN

    return HOST_MALFORMED


# The stdlib access-line shape (BaseHTTPRequestHandler.log_request): every
# accepted request is logged as '"%s" %s %s' with (requestline, str(code),
# str(size)). Issue #185 reads the numeric status back out of that shape so
# the request log can be levelled by outcome; every other call shape -- a
# log_error diagnostic, a custom log_message -- carries no status.
_ACCESS_LINE_FMT = '"%s" %s %s'


def _access_status(fmt, args):
    """The numeric HTTP status of a stdlib access line, or None (issue #185).

    The stdlib log_request() callback is the one caller that formats the
    access line with _ACCESS_LINE_FMT and carries the status as its second
    argument; that is the only shape a severity can be read from. Every
    other call yields None, and the extraction never raises on unusual
    formatting: a missing, non-numeric or mis-typed status simply reads as
    "no status" and the caller falls back to the path policy.
    """
    if fmt != _ACCESS_LINE_FMT or len(args) != 3:
        return None
    try:
        return int(args[1])
    except (TypeError, ValueError):
        return None


class Handler(BaseHTTPRequestHandler):
    def handle_one_request(self):
        # Stamp the request start so the single per-request log line can report
        # latency; the stdlib handle() loop calls this once per request.
        self._req_start = time.monotonic()
        # Observe this request's route + wall-clock duration for the metrics surface
        # (issue #92). The finally records even when the request ends the connection
        # (a 400, a keep-alive close, ...); a metrics failure must never break request
        # handling, so the observation is fully isolated.
        try:
            return super().handle_one_request()
        finally:
            # The observation is fully isolated: a metrics failure must never break
            # request handling, so it is suppressed entirely.
            with contextlib.suppress(Exception):
                record_request_duration(
                    _route_label(getattr(self, "path", "")), time.monotonic() - self._req_start
                )

    def log_message(self, fmt, *args):
        # The stdlib http.server request log is muted here (issue #91); route every
        # request through the module logger instead so the service leaves a levelled,
        # time-stamped trail. One bounded line per request: client + request line
        # (method + path) + status + size + elapsed. Severity follows the response
        # status (issue #185): 5xx logs ERROR and 4xx WARNING whatever the path, so
        # a failed probe is never hidden at DEBUG and server errors are separable
        # from routine traffic. Successful requests keep the quiet policy: polled
        # health/metrics paths (issues #90/#92) go to DEBUG to avoid flooding the
        # operational log; other successful requests go to INFO.
        line = fmt % args
        path = urlparse(getattr(self, "path", "")).path
        start = getattr(self, "_req_start", None)
        elapsed = "" if start is None else f" {time.monotonic() - start:.2f}s"
        message = f"{self.address_string()} - {line}{elapsed}"
        status = _access_status(fmt, args)
        if status is not None and 500 <= status < 600:
            log.error(message)
        elif status is not None and 400 <= status < 500:
            log.warning(message)
        elif path in HEALTH_PROBE_PATHS or path == METRICS_PATH:
            log.debug(message)
        else:
            log.info(message)

    def log_error(self, fmt, *args):
        # The stdlib funnels non-access diagnostics (request-line parse failures,
        # send_error() annotations, socket timeouts) through log_error(), which
        # by default forwards them to log_message() -- where a polled path would
        # demote the diagnostic to DEBUG (issue #185). These describe a failure,
        # so emit them at ERROR with the same bounded client context as the
        # access lines. Formatting is best-effort: unusual arguments must never
        # raise inside the logging path, so an unformattable diagnostic still
        # logs, with its raw shape.
        try:
            line = fmt % args
        except (TypeError, ValueError, KeyError):
            line = f"{fmt} {args}"
        log.error(f"{self.address_string()} - {line}")

    def _send_security_headers(self):
        """Baseline browser-protection headers on every response (issue #141).

        The WebUI is loopback-only by default, but when an operator publishes it on
        a non-loopback interface (WEBUI_PUBLISH, issue #81) these are the standard
        baseline headers for any web-exposed surface (CWE-693): nosniff stops MIME
        sniffing of the JSON/asset bodies, the referrer policy limits cross-origin
        referrer leakage, and X-Frame-Options is clickjacking protection. A
        Content-Security-Policy is deliberately out of scope: index.html uses inline
        style attributes, so a strict style-src would break the UI without
        'unsafe-inline' -- CSP is a separate, larger change.
        """
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("X-Frame-Options", "SAMEORIGIN")  # DENY for a standalone app

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_unauthorized(self):
        """401 with a WWW-Authenticate challenge, mirroring _send_json's framing."""
        body = json.dumps({"error": "unauthorized"}).encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Bearer realm="visionkb-webui"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, content_type=None, session_cookie=None):
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send_json({"error": "not found"}, 404)
            return
        if content_type is None:
            content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if session_cookie:
            self.send_header("Set-Cookie", session_cookie)
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _send_metrics(self):
        """Emit the Prometheus text-exposition body (issue #92); never raises.

        ``render_metrics`` degrades the failed-task series to empty on a tracker
        read failure, so this is a pure 200 -- a scrape never reads 500.
        """
        body = render_metrics()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    # --- access control (issue #81) ---------------------------------------
    def _presented_bearer(self):
        """The bearer token from the Authorization header, if present."""
        auth = self.headers.get("Authorization", "")
        if auth[:7].lower() == "bearer ":
            return auth[7:].strip() or None
        return None

    def _presented_session_sig(self):
        """The WEBUI_SESSION cookie value (an hmac signature), if present."""
        cookie = self.headers.get("Cookie", "")
        prefix = SESSION_COOKIE_NAME + "="
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith(prefix):
                return part[len(prefix) :] or None
        return None

    def _is_authorized(self, token):
        """Constant-time check that the request presents the token (bearer or cookie)."""
        expected = _session_signature(token)
        bearer = self._presented_bearer()
        if bearer is not None and hmac.compare_digest(bearer, token):
            return True
        sig = self._presented_session_sig()
        return sig is not None and hmac.compare_digest(sig, expected)

    def _authorized(self):
        """Whether a *read* route may be served. Open when no secret is configured
        (the bind policy then guarantees loopback-only); gated when one is."""
        token = _active_token()
        return True if not token else self._is_authorized(token)

    def _write_authorized(self):
        """Whether the write surface may be served. Disabled (401) when no secret is
        configured, so a bare start can never be reconfigured."""
        token = _active_token()
        if not token:
            return False
        return self._is_authorized(token)

    def _session_cookie(self):
        """A signed Set-Cookie value so a browser session can reach the gated data
        routes; issued only when a secret is configured. Returns None otherwise."""
        token = _active_token()
        if not token:
            return None
        return (
            f"{SESSION_COOKIE_NAME}={_session_signature(token)}; HttpOnly; SameSite=Strict; Path=/"
        )

    # --- tokenless Host trust boundary (issue #178) -----------------------
    def _tokenless_host_ok(self):
        """Enforce the tokenless Host guard; True when the request may proceed.

        With a WEBUI_TOKEN configured the existing bearer/session policy is the
        access-control boundary -- and legitimate LAN/proxy hostnames must keep
        working -- so this is a no-op there. In tokenless mode the loopback bind
        is the only network boundary, so the single Host authority is validated
        -- strictly, without DNS -- *before* any routing: an exact-loopback
        authority passes; missing/duplicate/malformed authorities are refused
        with 400 and syntactically valid non-loopback ones with 403, before any
        loader or writer runs and before a cookie is issued. HTTP/1.0 requests
        without a Host are refused too (400): the guard is not optional.
        """
        if _active_token():
            return True
        values = self.headers.get_all("Host") or []
        if len(values) != 1:
            self._send_json({"error": "missing or duplicate Host header"}, 400)
            return False
        verdict = _parse_host_authority(values[0])
        if verdict == HOST_FOREIGN:
            self._send_json({"error": "forbidden host"}, 403)
            return False
        if verdict != HOST_ALLOWED:
            self._send_json({"error": "malformed Host header"}, 400)
            return False
        return True

    def do_POST(self):
        # Tokenless Host trust boundary (issue #178): before any routing, so a
        # foreign authority never reaches the write surface (or its 404/401).
        if not self._tokenless_host_ok():
            return
        parsed = urlparse(self.path)
        if parsed.path != "/api/config":
            self._send_json({"error": "unknown route"}, 404)
            return
        # The write surface is ALWAYS gated: with a secret it requires a valid
        # credential; without one it is disabled (401), so a bare loopback start
        # can never be reconfigured -- the unauthenticated-write core of issue #81.
        if not self._write_authorized():
            self._send_unauthorized()
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (ValueError, TypeError):
            n = 0
        if n > MAX_POST_BODY:
            self._send_json({"error": "body too large"}, 413)
            return
        try:
            body = self.rfile.read(n) if n else b""
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        if not isinstance(data, dict):
            self._send_json({"error": "body must be a JSON object"}, 400)
            return

        ALLOWED = {
            "ollama_base": str,
            "vision_model": str,
            "embed_model": str,
            "max_dim": int,
            "save_every": int,
            "supported_images": list,
            "source_dir": list,
        }
        for key in data:
            if key not in ALLOWED:
                self._send_json({"error": f"unknown field: {key}"}, 400)
                return
            val = data[key]
            exp = ALLOWED[key]
            if isinstance(val, bool) or not isinstance(val, exp):
                self._send_json({"error": f"field {key} must be {exp.__name__}"}, 400)
                return
            if exp is list and not all(isinstance(item, str) for item in val):
                self._send_json({"error": f"field {key} must be a list of strings"}, 400)
                return

        # Config hardening (issue #81, CWE-918): even for an authenticated write,
        # refuse values that would redirect the pipeline off-box (SSRF/data exfil)
        # or point it at arbitrary folders.
        if "ollama_base" in data:
            err = _validate_ollama_base(data["ollama_base"])
            if err:
                self._send_json({"error": err}, 400)
                return
        if "source_dir" in data:
            err = _validate_source_dir(data["source_dir"])
            if err:
                self._send_json({"error": err}, 400)
                return

        cfg_path = Path(viewdata.DATA.config_path)
        try:
            with open(cfg_path, encoding="utf-8") as fh:
                current = json.load(fh)
        except (OSError, ValueError):
            self._send_json({"error": "could not read current config"}, 500)
            return

        _backup_and_prune(cfg_path)
        current.update(data)
        config_loader._write_config(cfg_path, current)
        self._send_json({"saved": True, "restart_required": True})

    def do_GET(self):
        # Tokenless Host trust boundary (issue #178): before any routing --
        # health probes included -- so a foreign authority never reaches a
        # loader, a file read, or the cookie issuance below. A loopback probe
        # passes the guard and keeps its unauthenticated 200.
        if not self._tokenless_host_ok():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        # Liveness probe (issue #90), answered first and ALWAYS unauthenticated: an
        # orchestrator must be able to poll it without a token (a 401 would read as
        # "unhealthy"). Pure liveness: it must return 200 even when the tracker/config
        # artifacts are absent and must never raise -- a 500 reads as "unhealthy".
        # _git_sha() degrades to "unknown", so the body is always a 200 liveness answer.
        if path in HEALTH_PROBE_PATHS:
            self._send_json({"status": "ok", "version": _git_sha()})
            return

        # Operational scrape endpoint (issue #92): a minimal, stdlib-only Prometheus
        # text-exposition. Like the health probes it stays unauthenticated -- a
        # scraper must reach it without a token (a 401 would read as "unscrapable")
        # -- and, like them, its successful scrapes are routed to DEBUG (see
        # log_message) so a tight scrape loop never floods the operational log. It
        # never raises and degrades to an empty failed-task series when the tracker
        # is absent, so a scrape never reads 500 (which an orchestrator would read
        # as "down").
        if path == METRICS_PATH:
            self._send_metrics()
            return

        # The app shell and its static assets carry no pipeline data, so they stay
        # open (a browser can load the UI even when the data routes are gated); a
        # signed session cookie (when a secret is configured) then lets the browser's
        # subsequent data requests pass the gate below.
        if path in ("/", "/index.html"):
            self._send_file(
                os.path.join(SCRIPT_DIR, "index.html"),
                "text/html; charset=utf-8",
                self._session_cookie(),
            )
            return
        if path in STATIC_ASSETS:
            self._send_file(os.path.join(SCRIPT_DIR, path.lstrip("/")), STATIC_ASSETS[path])
            return

        # Data routes -- /api/* and /thumb/* -- serve pipeline outputs (captions, OCR,
        # entities, and full-res image bytes). Gate them behind the shared secret when
        # one is configured (CWE-306 defense-in-depth). Without a secret the bind
        # policy in main() guarantees a loopback-only bind, so local reads stay open
        # (the bare `python3 frontend.py` path).
        is_data_route = path.startswith("/api/") or path.startswith("/thumb/")
        if is_data_route and not self._authorized():
            self._send_unauthorized()
            return

        if path == "/api/overview":
            work_name = qs.get("work", ["work1"])[0]
            self._send_json(viewdata.DATA.build_overview(work_name))
            return

        if path == "/api/works":
            self._send_json(viewdata.DATA.list_per_source_works())
            return

        if path == "/api/config":
            self._send_json({"environment": viewdata.DATA.env_name, "config": _redact_config()})
            return

        if path == "/api/tags":
            self._send_json(viewdata.DATA.load_tags_index())
            return

        if path == "/api/logs":
            self._send_json(viewdata.DATA.load_logs())
            return

        if path == "/api/telemetry":
            work_name = qs.get("work", ["work1"])[0]
            self._send_json(viewdata.DATA.load_telemetry(work_name))
            return

        if path == "/api/timeline":
            limit = None
            if qs.get("limit", [None])[0]:
                try:
                    limit = int(qs["limit"][0])
                except ValueError:
                    limit = None
            offset = 0
            if qs.get("offset", [None])[0]:
                try:
                    offset = int(qs["offset"][0])
                except ValueError:
                    offset = 0
            status_filter = qs.get("status", [None])[0]
            tag_filter = qs.get("tag", [None])[0]
            query = qs.get("q", [None])[0]
            try:
                window_limit = int(qs.get("window", [viewdata.TIMELINE_WINDOW_DEFAULT])[0])
            except (TypeError, ValueError):
                window_limit = viewdata.TIMELINE_WINDOW_DEFAULT
            if window_limit not in viewdata.TIMELINE_WINDOWS:
                window_limit = viewdata.TIMELINE_WINDOW_DEFAULT
            mtime_from = _query_float(qs, "mtime_from")
            mtime_to = _query_float(qs, "mtime_to")
            if (mtime_from is None) != (mtime_to is None):
                mtime_from = mtime_to = None
            elif mtime_from is not None and mtime_from > mtime_to:
                mtime_from, mtime_to = mtime_to, mtime_from
            self._send_json(
                viewdata.DATA.build_timeline(
                    limit=limit,
                    offset=offset,
                    status_filter=status_filter,
                    tag_filter=tag_filter,
                    query=query,
                    mtime_from=mtime_from,
                    mtime_to=mtime_to,
                    window_limit=window_limit,
                )
            )
            return

        if path == "/api/record":
            filename = qs.get("filename", [None])[0]
            source_key = qs.get("source_key", [None])[0]
            if not filename:
                self._send_json({"error": "filename required"}, 400)
                return
            rec = viewdata.DATA.load_record(
                unquote(filename), unquote(source_key) if source_key else None
            )
            if rec is None:
                self._send_json({"error": "not found"}, 404)
            else:
                self._send_json(rec)
            return

        if path.startswith("/thumb/"):
            filename = unquote(path[len("/thumb/") :])
            source_key = qs.get("source_key", [None])[0]
            serve_original = qs.get("original", [None])[0] == "1"
            if serve_original:
                orig = viewdata.DATA.find_original(
                    filename, unquote(source_key) if source_key else None
                )
                if orig is None:
                    self._send_json({"error": "original not found"}, 404)
                else:
                    self._send_file(orig, mimetypes.guess_type(orig)[0])
            else:
                thumb = viewdata.DATA._thumb_path_for(filename)
                if thumb is None:
                    self._send_json({"error": "thumb not generated"}, 404)
                else:
                    self._send_file(thumb, "image/jpeg")
            return

        self._send_json({"error": "unknown route"}, 404)


def main():
    parser = argparse.ArgumentParser(description="Screenshot KB WebUI server")
    parser.add_argument(
        "-env",
        default=config_loader.DEFAULT_ENV,
        help="environment name; omit for the default (.workspace/). "
        "Unknown names are refused — list via "
        "'environment_admin.sh init' or backend.py auto-create.",
    )
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--open", action="store_true", help="open the UI in the default browser")
    args = parser.parse_args()
    # Configure the service's operational logger first, so the startup banner and
    # every request below are levelled and time-stamped. `logging` is stdlib.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # Bind policy (issue #81, CWE-306): a non-loopback bind exposes the service on
    # the network, so it requires a shared secret. Without one we refuse to start
    # rather than silently expose screenshot-derived data on every interface.
    token = _active_token()
    if not _host_is_loopback_only(args.host) and not token:
        parser.error(
            f"refusing to bind the non-loopback interface '{args.host}' without a shared "
            "secret. Set WEBUI_TOKEN to expose the WebUI on all interfaces, or bind to "
            "127.0.0.1 for local-only use."
        )
    if token:
        log.info(
            "Authentication enabled: /api/*, /thumb/* and POST /api/config require "
            "WEBUI_TOKEN (bearer or session cookie)"
        )
    else:
        log.info(
            "Authentication disabled: loopback-only start; the POST /api/config write "
            "surface is disabled"
        )

    try:
        env_name, config = config_loader.resolve_environment(args.env, auto_bootstrap=False)
    except (RuntimeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    data = viewdata.ViewData(env_name=env_name, env_config=config)
    data.tracker_path = str(config["tracker_path"])
    data.config_path = str(config_loader.config_path_for(env_name))
    data.annot_path = str(config["annotations_path"])
    data.wiki_path = str(config["exports_dir"] / "wiki.ndjson")
    data.tags_path = str(config["exports_dir"] / "tags_index.json")
    data.thumb_dir = str(config["thumbnails_dir"])
    viewdata.install(data)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    log.info("WebUI running at %s", url)
    log.info("Serving from %s", ROOT)
    log.info(
        "Sources: tracker=%s annotations=%s wiki=%s tags=%s thumbs=%s",
        data.tracker_path,
        data.annot_path,
        data.wiki_path,
        data.tags_path,
        data.thumb_dir,
    )
    if args.open:
        with contextlib.suppress(Exception):
            webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
        httpd.shutdown()


if __name__ == "__main__":
    main()

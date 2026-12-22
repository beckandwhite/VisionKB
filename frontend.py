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
    so a bare start can neither be exposed nor reconfigured.
Health/liveness probes stay unauthenticated in every case (an orchestrator must
be able to poll them; a 401 would read as "unhealthy").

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
import subprocess  # nosec B404
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

UTC = timezone.utc

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import config_loader  # noqa: E402
import tracker  # noqa: E402

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = SCRIPT_DIR

# Resolved in main() via config_loader.resolve_environment(..., auto_bootstrap=False).
# This module is read-only: it never creates a config, so an uninitialised
# environment fails fast with an actionable message instead of a silent copy.
CURRENT_ENV, TRACKER_PATH, CONFIG_PATH = None, None, None
ANNOT_PATH = WIKI_PATH = TAGS_PATH = THUMB_DIR = None
ENV_CONFIG = None

OCR_LINE_MAX = 100
OCR_LINES_MAX = 8
TIMELINE_DEFAULT_LIMIT = 150
TIMELINE_WINDOW_DEFAULT = 50
TIMELINE_WINDOWS = (50, 100, 150, 200)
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
# request-log lines are routed to DEBUG (see Handler.log_message) to avoid flooding
# the operational trail. The route and the quiet-logging set share this single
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
# route -> {"sum": float, "count": int, "buckets": [cumulative count per boundary]}
_request_histogram = {}


def _route_label(raw_path):
    """A bounded, stable route label for the request-duration histogram.

    Fixed API/shell routes are labelled as-is, but the /thumb/ route carries a
    per-file tail that would blow up label cardinality, so it collapses to its
    /thumb/ prefix. A blank or malformed target collapses to "-" so a bad request
    still lands in a bounded label rather than escaping the series.
    """
    if not raw_path:
        return "-"
    path = str(raw_path).split("?", 1)[0]
    if path.startswith("/thumb/"):
        return "/thumb/"
    return path or "-"


def _metric_label(value):
    """Escape a label value for the Prometheus text format (no injection)."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def record_request_duration(route, seconds):
    """Accumulate one request-duration observation into the per-route histogram.

    Thread-safe. A non-finite or negative duration is ignored so a clock skew or a
    bad read can never poison the series.
    """
    if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
        return
    with _metrics_lock:
        entry = _request_histogram.get(route)
        if entry is None:
            entry = {"sum": 0.0, "count": 0, "buckets": [0] * len(METRICS_HISTOGRAM_BUCKETS)}
            _request_histogram[route] = entry
        entry["sum"] += float(seconds)
        entry["count"] += 1
        for i, boundary in enumerate(METRICS_HISTOGRAM_BUCKETS):
            if seconds <= boundary:
                entry["buckets"][i] += 1
            else:
                break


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
            _, tasks, _ = load_tracker()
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


# ---------------------------------------------------------------------------
# Per-work metric registry
# Keys are work names; absence means fall back to latency (vision_latency_s).
# Each entry: chart_value(result) -> number, chart_unit: str,
#             overview_extras: bool (compute empty_result_rate + error_rate).
# ---------------------------------------------------------------------------


def _work2_lines(result):
    output = (result or {}).get("output") or {}
    text = output.get("text") or []
    if isinstance(text, list):
        return len(text)
    if isinstance(text, str):
        return len([ln for ln in text.splitlines() if ln.strip()])
    return 0


def _work2_ocr_text(result):
    """Extract OCR lines from a work2 result as a list of strings."""
    output = (result or {}).get("output") or {}
    text = output.get("text")
    if isinstance(text, list):
        return [str(line) for line in text]
    if isinstance(text, str):
        return [ln for ln in text.splitlines() if ln.strip()]
    return []


WORK_METRIC_REGISTRY = {
    "work2": {
        "chart_value": _work2_lines,
        "chart_unit": "lines",
        "overview_extras": True,
    },
}


def list_per_source_works():
    """Return names of enabled per_source works from the active config."""
    if not ENV_CONFIG:
        return []
    return [
        w["name"]
        for w in ENV_CONFIG.get("works", [])
        if w.get("enabled") and w.get("scope") == "per_source"
    ]


def _json_safe(v):
    """Recursively convert non-JSON-serialisable values (Path, etc.) to strings."""
    if isinstance(v, os.PathLike):
        return str(v)
    if isinstance(v, dict):
        return {k: _json_safe(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_json_safe(item) for item in v]
    return v


def _redact_config():
    """Return a JSON-safe, redacted copy of ENV_CONFIG.

    - Keys whose name contains 'key', 'token', or 'secret' are replaced with '***'.
    - TAG_LIST is replaced with a count string to avoid sending thousands of tags.
    - Path objects are serialised as strings.
    """
    if not ENV_CONFIG:
        return {}
    secret_substrings = ("key", "token", "secret")
    out = {}
    for k, v in ENV_CONFIG.items():
        if any(s in k.lower() for s in secret_substrings):
            out[k] = "***"
        elif k == "TAG_LIST":
            tag_count = len(str(v).split()) if v else 0
            out[k] = f"<{tag_count} tags>"
        else:
            out[k] = _json_safe(v)
    return out


# ---------------------------------------------------------------------------
# Loaders (fresh per request; defensive)
# ---------------------------------------------------------------------------


def load_tracker():
    """Return (sources, tasks, runs) from _tracker.json.
    Missing/corrupt/old-schema -> ({}, {}). The registry is read through the
    shared tracker module so the schema stays consistent with the writers."""
    payload = tracker.load_registry(TRACKER_PATH)
    return (payload.get("sources", {}), payload.get("tasks", {}), payload.get("runs", {}))


def load_work_results():
    """Return the latest valid configured JSONL result by work and source key."""
    results = {}
    if not ENV_CONFIG:
        return results
    for work in ENV_CONFIG.get("works", []):
        result_file = work.get("result_file")
        if not result_file or work.get("output") != "jsonl":
            continue
        path = ENV_CONFIG["env_dir"] / result_file
        by_source = {}
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        record = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    source_key = record.get("source_key")
                    if source_key:
                        by_source[source_key] = record
        except FileNotFoundError:
            pass  # layer not built yet -- normal on a fresh install
        except OSError as exc:
            log.warning("could not read %s: %s", path, exc)
        results[work.get("name")] = by_source
    return results


def _work_result(results, work_name, source_key):
    return (results.get(work_name) or {}).get(source_key) or {}


def _duration_seconds(record):
    started = _iso_to_epoch(record.get("started_at"))
    finished = _iso_to_epoch(record.get("finished_at"))
    if started and finished and finished >= started:
        return round(finished - started, 2)
    return None


def _task_duration_seconds(task):
    started = _iso_to_epoch(task.get("worker_started_at"))
    finished = _iso_to_epoch(task.get("worker_finished_at"))
    if started and finished and finished >= started:
        return round(finished - started, 2)
    return None


def _display_status(task):
    status = task.get("status")
    if status == "finished":
        return "ok"
    if status == "error":
        return "fail"
    if status == "running":
        return "pending"
    return "none"


def load_telemetry(work_name="work1"):
    """Reconstruct telemetry rows from the tracker (newest last).

    Each processed file yields one row: {timestamp, filename, source_key,
    work_name, vision_latency_s, chart_value, chart_unit, status}.
    chart_value / chart_unit come from WORK_METRIC_REGISTRY when an entry
    exists for work_name (joined with the work's result JSONL on source_key);
    otherwise chart_value == vision_latency_s and chart_unit == "s".
    """
    sources, tasks, _ = load_tracker()
    registry_entry = WORK_METRIC_REGISTRY.get(work_name)
    work_results = {}
    if registry_entry:
        work_results = load_work_results().get(work_name) or {}
    rows = []
    for task in tasks.values():
        if task.get("work_name") != work_name:
            continue
        if task.get("status") != "finished":
            continue
        source_key = task.get("source_key")
        source = sources.get(source_key, {})
        duration = _task_duration_seconds(task)
        if not source or duration is None:
            continue
        if registry_entry:
            result = work_results.get(source_key) or {}
            chart_value = registry_entry["chart_value"](result)
            chart_unit = registry_entry["chart_unit"]
        else:
            chart_value = duration
            chart_unit = "s"
        rows.append(
            {
                "timestamp": task.get("worker_finished_at"),
                "filename": source.get("filename"),
                "source_key": source_key,
                "work_name": work_name,
                "vision_latency_s": duration,
                "chart_value": chart_value,
                "chart_unit": chart_unit,
                "status": "ok",
            }
        )
    rows.sort(key=lambda row: row.get("timestamp") or "")
    return rows


def load_logs():
    """Return error tasks newest-first as [{filename, work_name, last_error, last_error_at}]."""
    sources, tasks, _ = load_tracker()
    rows = []
    for task in tasks.values():
        if task.get("status") != "error":
            continue
        source_key = task.get("source_key")
        source = sources.get(source_key, {})
        rows.append(
            {
                "filename": source.get("filename"),
                "work_name": task.get("work_name"),
                "last_error": task.get("last_error"),
                "last_error_at": task.get("last_error_at"),
            }
        )
    rows.sort(key=lambda r: r.get("last_error_at") or "", reverse=True)
    return rows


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


def load_annotations():
    """Return {filename: record} from _annotations.jsonl. embedding stripped."""
    by_name = {}
    try:
        with open(ANNOT_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                rec.pop("embedding_vector", None)
                name = rec.get("filename") or "unknown"
                by_name[name] = rec
    except FileNotFoundError:
        pass  # artifact not built yet -- silent by design
    except OSError as exc:
        log.warning("could not read %s: %s", ANNOT_PATH, exc)
    return by_name


def load_wiki():
    """Return {filename: record} from the environment's wiki.ndjson."""
    by_name = {}
    try:
        with open(WIKI_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                name = rec.get("filename") or "unknown-{}".format(rec.get("sid", ""))
                by_name[name] = rec
    except FileNotFoundError:
        pass  # artifact not built yet -- silent by design
    except OSError as exc:
        log.warning("could not read %s: %s", WIKI_PATH, exc)
    return by_name


def load_tags_index():
    """Return the raw tags_index.json object, or a minimal empty shape."""
    try:
        with open(TAGS_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        pass  # artifact not built yet -- silent by design
    except OSError as exc:
        log.warning("could not read %s: %s", TAGS_PATH, exc)
    except (ValueError, TypeError) as exc:
        log.warning("could not parse %s: %s", TAGS_PATH, exc)
    return {"total_screenshots": 0, "unique_tags": 0, "top_tags": [], "edges": []}


# ---------------------------------------------------------------------------
# Derived views
# ---------------------------------------------------------------------------


def _iso_to_epoch(iso_str):
    if not iso_str:
        return 0.0
    try:
        return datetime.fromisoformat(iso_str).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _query_float(qs, key):
    value = qs.get(key, [None])[0]
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _human_duration(seconds):
    seconds = int(round(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d > 0:
        return f"{d}d {h}h"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def _truncate_ocr(ocr_text):
    """Cap length + line count for in-list display; full text via /api/record."""
    lines = ocr_text or []
    out = [str(line)[:OCR_LINE_MAX] for line in lines[:OCR_LINES_MAX]]
    truncated = len(lines) > OCR_LINES_MAX
    return out, truncated


def _thumb_path_for(filename):
    """Absolute path to thumbnails/<stem>.jpg, or None if absent.

    Thumbnails are flat files in THUMB_DIR, so ``filename`` is reduced to its
    basename and the joined path is confined to THUMB_DIR (CWE-22: a ``../``
    or absolute ``filename`` must never resolve outside the thumbnail dir)."""
    if not filename or os.path.isabs(filename):
        return None
    name = os.path.basename(filename.replace("\\", "/"))
    if name in ("", ".", ".."):
        return None
    stem = os.path.splitext(name)[0]
    thumb_dir = os.path.abspath(THUMB_DIR)
    path = os.path.abspath(os.path.join(thumb_dir, stem + ".jpg"))
    if os.path.commonpath([thumb_dir, path]) != thumb_dir:
        return None
    return path if os.path.isfile(path) else None


def _find_original(filename, source_key=None):
    """Absolute path to the full-res original for a thumbnail filename, or None.

    Used by /thumb/<file>?original=1 so a thumbnail can be clicked through to
    its source image. Looked up via the annotation record's "filepath"."""
    if not filename:
        return None
    sources, _, _ = load_tracker()
    key = source_key if (source_key and source_key in sources) else None
    if key is None:
        key = next((k for k in sources if sources[k].get("filename") == filename), None)
    if key and os.path.isfile(key):
        return key
    rec = load_annotations().get(filename)
    path = rec.get("filepath") if rec else None
    if path and os.path.isfile(path):
        return path
    return None


def build_overview(work_name="work1"):
    """Backlog status + ETA from the tracker.

    Reports how many pictures are still unprocessed and the estimated time
    left, derived from the speed of the most recently processed files.

      `processed` mirrors the backend's own "done" predicate (backend.py):
    a file counts as handled when it has a finished_at or processed_at stamp,
    so the backlog reflects the vision queue regardless of KB-layer stages.
    """
    sources, tasks, runs = load_tracker()
    telemetry = load_telemetry(work_name)
    results = load_work_results()

    active_sources = {key for key, source in sources.items() if not source.get("missing")}
    total = len(active_sources)
    processed = sum(
        1
        for task in tasks.values()
        if task.get("work_name") == work_name
        and task.get("worker_finished_at")
        and task.get("source_key") in active_sources
    )
    remaining = max(total - processed, 0)

    # Speed = mean vision_latency_s of the most recent 5 processed files.
    # telemetry is newest-last; take trailing rows with a numeric latency.
    window = []
    for r in reversed(telemetry):
        lat = r.get("vision_latency_s")
        if isinstance(lat, (int, float)):
            window.append(float(lat))
        if len(window) >= 5:
            break
    window.reverse()
    has_speed = bool(window)
    avg_latency = (sum(window) / len(window)) if window else 0.0

    eta_seconds = remaining * avg_latency
    eta_human = _human_duration(eta_seconds) if remaining else "0m"
    projected_finish = (
        (datetime.now(tz=UTC) + timedelta(seconds=eta_seconds)).isoformat()
        if (remaining and has_speed)
        else ""
    )

    extra = {}
    registry_entry = WORK_METRIC_REGISTRY.get(work_name)
    if registry_entry and registry_entry.get("overview_extras"):
        work_results = results.get(work_name) or {}
        chart_fn = registry_entry["chart_value"]
        ok_source_keys = [
            t.get("source_key")
            for t in tasks.values()
            if t.get("work_name") == work_name
            and t.get("status") == "finished"
            and t.get("source_key") in active_sources
        ]
        total_ok = len(ok_source_keys)
        empty = sum(1 for sk in ok_source_keys if chart_fn(work_results.get(sk) or {}) == 0)
        error_count = sum(
            1
            for t in tasks.values()
            if t.get("work_name") == work_name
            and t.get("status") == "error"
            and t.get("source_key") in active_sources
        )
        total_attempted = total_ok + error_count
        extra["empty_result_rate"] = round(empty / total_ok, 3) if total_ok else None
        extra["error_rate"] = round(error_count / total_attempted, 3) if total_attempted else None

    return {
        "environment": CURRENT_ENV,
        "total": total,
        "processed": processed,
        "remaining": remaining,
        "avg_latency_s": round(avg_latency, 2),
        "speed_window": len(window),
        "has_speed": has_speed,
        "eta_seconds": int(eta_seconds),
        "eta_human": eta_human,
        "projected_finish_iso": projected_finish,
        **extra,
    }


def _timeline_histogram(values, bucket_count=48):
    """Return a stable modification-time domain and density buckets."""
    valid = sorted(value for value in values if math.isfinite(value))
    if not valid:
        return None, None, []
    minimum, maximum = valid[0], valid[-1]
    if minimum == maximum:
        return minimum, maximum, [{"start": minimum, "end": minimum, "count": len(valid)}]

    width = (maximum - minimum) / bucket_count
    buckets = [
        {"start": minimum + i * width, "end": minimum + (i + 1) * width, "count": 0}
        for i in range(bucket_count)
    ]
    for value in valid:
        index = min(int((value - minimum) / width), bucket_count - 1)
        buckets[index]["count"] += 1
    return minimum, maximum, buckets


def build_timeline(
    limit=None,
    offset=0,
    status_filter=None,
    tag_filter=None,
    query=None,
    mtime_from=None,
    mtime_to=None,
    window_limit=TIMELINE_WINDOW_DEFAULT,
):
    """Build a newest-first timeline from tracked sources and configured work."""
    annotations = load_annotations()
    sources, tasks, _ = load_tracker()
    results = load_work_results()
    work1_results = results.get("work1") or {}
    work2_results = results.get("work2") or {}
    wiki = load_wiki()
    task_by_source = {
        task.get("source_key"): task for task in tasks.values() if task.get("work_name") == "work1"
    }

    rows = []
    for source_key, entry in sources.items():
        if entry.get("missing"):
            continue
        name = entry.get("filename") or os.path.basename(source_key)
        legacy = annotations.get(name, {})
        result = work1_results.get(source_key, {})
        output = result.get("output") or {}
        answer = output.get("answer") or legacy.get("caption") or ""
        task = task_by_source.get(source_key, {})
        status = _display_status(task)
        duration = _task_duration_seconds(task)
        tags = legacy.get("tags") or []
        ocr = _work2_ocr_text(work2_results.get(source_key, {})) or legacy.get("OCR_text") or []
        mtime_iso = entry.get("modified_at") or legacy.get("mtime_iso") or ""
        ocr_trunc, truncated = _truncate_ocr(ocr)
        rows.append(
            {
                "source_key": source_key,
                "filename": name,
                "mtime_iso": mtime_iso,
                "mtime_epoch": _iso_to_epoch(mtime_iso),
                "status": status,
                "quality": legacy.get("quality_score"),
                "answer": answer,
                "caption": answer,
                "tags": tags,
                "ocr_text": ocr_trunc,
                "ocr_truncated": truncated,
                "entities": legacy.get("entities") or [],
                "telem_latency_s": duration,
                "telem_status": task.get("status"),
                "telem_timestamp": task.get("worker_finished_at"),
                "telem_error": output.get("error"),
                "in_wiki": name in wiki,
                "has_thumb": _thumb_path_for(name) is not None,
                "original_path": source_key,
            }
        )

    rows.sort(key=lambda row: row["mtime_epoch"], reverse=True)
    window_limit = window_limit if window_limit in TIMELINE_WINDOWS else TIMELINE_WINDOW_DEFAULT
    rows = rows[:window_limit]
    domain_min, domain_max, buckets = _timeline_histogram(
        [row["mtime_epoch"] for row in rows if row["mtime_epoch"] > 0]
    )
    total_rows = len(rows)

    if mtime_from is not None and mtime_to is not None:
        rows = [r for r in rows if mtime_from <= r["mtime_epoch"] <= mtime_to]
    if tag_filter:
        rows = [r for r in rows if tag_filter in r["tags"]]
    # Status filter removed\n
    if query:
        q = query.lower()
        rows = [r for r in rows if q in (r["answer"] or "").lower()]

    shown_total = len(rows)
    page = rows[offset : offset + limit] if limit is not None else rows
    return {
        "rows": page,
        "shown": len(page),
        "shown_total": shown_total,
        "total_rows": total_rows,
        "has_more": (offset + len(page)) < shown_total,
        "mtime_min_epoch": domain_min,
        "mtime_max_epoch": domain_max,
        "mtime_buckets": buckets,
    }


def load_record(filename, source_key=None):
    """Return a full normalized record for a tracked source."""
    sources, tasks, _ = load_tracker()
    if source_key not in sources:
        source_key = next(
            (key for key, source in sources.items() if source.get("filename") == filename), None
        )
    if not source_key or sources[source_key].get("missing"):
        return None
    source = sources[source_key]
    task = next(
        (
            item
            for item in tasks.values()
            if item.get("source_key") == source_key and item.get("work_name") == "work1"
        ),
        {},
    )
    legacy = load_annotations().get(source.get("filename"), {})
    all_results = load_work_results()
    result = _work_result(all_results, "work1", source_key)
    output = result.get("output") or {}
    answer = output.get("answer") or legacy.get("caption") or ""
    ocr = (
        _work2_ocr_text(_work_result(all_results, "work2", source_key))
        or legacy.get("OCR_text")
        or []
    )
    return {
        "source_key": source_key,
        "filename": source.get("filename") or filename,
        "original_path": source_key,
        "mtime_iso": source.get("modified_at") or legacy.get("mtime_iso") or "",
        "quality_score": legacy.get("quality_score"),
        "answer": answer,
        "caption": answer,
        "tags": legacy.get("tags") or [],
        "entities": legacy.get("entities") or [],
        "ocr_text": ocr,
        "ocr_truncated": False,
        "status": _display_status(task),
        "telem_status": task.get("status"),
        "telem_latency_s": _task_duration_seconds(task),
        "telem_error": (result.get("output") or {}).get("error"),
    }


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
        # (method + path) + status + size + elapsed. Health/liveness probes (the
        # HEALTH_PROBE_PATHS set, issue #90) and the metrics scrape endpoint
        # (METRICS_PATH, issue #92) are polled in a tight loop, so they go to DEBUG
        # to avoid flooding the operational log -- every such path answers 200.
        line = fmt % args
        path = urlparse(getattr(self, "path", "")).path
        start = getattr(self, "_req_start", None)
        elapsed = "" if start is None else f" {time.monotonic() - start:.2f}s"
        message = f"{self.address_string()} - {line}{elapsed}"
        if path in HEALTH_PROBE_PATHS or path == METRICS_PATH:
            log.debug(message)
        else:
            log.info(message)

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

    def do_POST(self):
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

        cfg_path = Path(CONFIG_PATH)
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
        # -- and, like them, it is routed to DEBUG (see log_message) so a tight scrape
        # loop never floods the operational log. It never raises and degrades to an
        # empty failed-task series when the tracker is absent, so a scrape never
        # reads 500 (which an orchestrator would read as "down").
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
            self._send_json(build_overview(work_name))
            return

        if path == "/api/works":
            self._send_json(list_per_source_works())
            return

        if path == "/api/config":
            self._send_json({"environment": CURRENT_ENV, "config": _redact_config()})
            return

        if path == "/api/tags":
            self._send_json(load_tags_index())
            return

        if path == "/api/logs":
            self._send_json(load_logs())
            return

        if path == "/api/telemetry":
            work_name = qs.get("work", ["work1"])[0]
            self._send_json(load_telemetry(work_name))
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
                window_limit = int(qs.get("window", [TIMELINE_WINDOW_DEFAULT])[0])
            except (TypeError, ValueError):
                window_limit = TIMELINE_WINDOW_DEFAULT
            if window_limit not in TIMELINE_WINDOWS:
                window_limit = TIMELINE_WINDOW_DEFAULT
            mtime_from = _query_float(qs, "mtime_from")
            mtime_to = _query_float(qs, "mtime_to")
            if (mtime_from is None) != (mtime_to is None):
                mtime_from = mtime_to = None
            elif mtime_from is not None and mtime_from > mtime_to:
                mtime_from, mtime_to = mtime_to, mtime_from
            self._send_json(
                build_timeline(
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
            rec = load_record(unquote(filename), unquote(source_key) if source_key else None)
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
                orig = _find_original(filename, unquote(source_key) if source_key else None)
                if orig is None:
                    self._send_json({"error": "original not found"}, 404)
                else:
                    self._send_file(orig, mimetypes.guess_type(orig)[0])
            else:
                thumb = _thumb_path_for(filename)
                if thumb is None:
                    self._send_json({"error": "thumb not generated"}, 404)
                else:
                    self._send_file(thumb, "image/jpeg")
            return

        self._send_json({"error": "unknown route"}, 404)


def main():
    global \
        CURRENT_ENV, \
        TRACKER_PATH, \
        CONFIG_PATH, \
        ANNOT_PATH, \
        WIKI_PATH, \
        TAGS_PATH, \
        THUMB_DIR, \
        ENV_CONFIG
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
        CURRENT_ENV, config = config_loader.resolve_environment(args.env, auto_bootstrap=False)
        ENV_CONFIG = config
    except (RuntimeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    TRACKER_PATH = str(config["tracker_path"])
    CONFIG_PATH = str(config_loader.config_path_for(CURRENT_ENV))
    ANNOT_PATH = str(config["annotations_path"])
    WIKI_PATH = str(config["exports_dir"] / "wiki.ndjson")
    TAGS_PATH = str(config["exports_dir"] / "tags_index.json")
    THUMB_DIR = str(config["thumbnails_dir"])

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    log.info("WebUI running at %s", url)
    log.info("Serving from %s", ROOT)
    log.info(
        "Sources: tracker=%s annotations=%s wiki=%s tags=%s thumbs=%s",
        TRACKER_PATH,
        ANNOT_PATH,
        WIKI_PATH,
        TAGS_PATH,
        THUMB_DIR,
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

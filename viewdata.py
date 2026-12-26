#!/usr/bin/env python3
"""Data / view-model layer for the screenshot knowledgebase WebUI (stdlib only).

Extracted from ``frontend.py`` (issue #143, SRP): the HTTP server keeps
routing, auth gating and the config-write surface; this module owns reading the
pipeline artifacts (tracker, work-result JSONL, annotations, wiki, tags index,
thumbnails) and turning them into view models (overview, timeline, record).

The loaders are parameterised by explicit paths and config via :class:`ViewData`
instead of reading module-level globals, so the data layer is coupled to its
inputs rather than to server boot. Nothing here has import-time side effects
(``tests/test_imports.py``).
"""

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone

import tracker

UTC = timezone.utc

log = logging.getLogger("viewdata")

OCR_LINE_MAX = 100
OCR_LINES_MAX = 8
TIMELINE_DEFAULT_LIMIT = 150
TIMELINE_WINDOW_DEFAULT = 50
TIMELINE_WINDOWS = (50, 100, 150, 200)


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


class ViewData:
    """Explicit paths + config for the loaders, replacing frontend.py's globals.

    ``frontend.main()`` resolves the environment once at startup and installs a
    populated instance via :func:`install`; the Handler then reads through the
    module-level ``DATA``. Fields default to ``None`` so an uninitialised
    instance degrades the same way the old module globals did.
    """

    def __init__(self, env_name=None, env_config=None):
        self.env_name = env_name
        self.env_config = env_config
        self.tracker_path = None
        self.config_path = None
        self.annot_path = None
        self.wiki_path = None
        self.tags_path = None
        self.thumb_dir = None

    def load_tracker(self):
        """Return (sources, tasks, runs) from _tracker.json.
        Missing/corrupt/old-schema -> ({}, {}). The registry is read through the
        shared tracker module so the schema stays consistent with the writers."""
        payload = tracker.load_registry(self.tracker_path)
        return (payload.get("sources", {}), payload.get("tasks", {}), payload.get("runs", {}))

    def load_work_results(self):
        """Return the latest valid configured JSONL result by work and source key."""
        results = {}
        if not self.env_config:
            return results
        for work in self.env_config.get("works", []):
            result_file = work.get("result_file")
            if not result_file or work.get("output") != "jsonl":
                continue
            path = self.env_config["env_dir"] / result_file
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

    def _work_result(self, work_name, source_key):
        return (self.load_work_results().get(work_name) or {}).get(source_key) or {}

    def load_telemetry(self, work_name="work1"):
        """Reconstruct telemetry rows from the tracker (newest last).

        Each processed file yields one row: {timestamp, filename, source_key,
        work_name, vision_latency_s, chart_value, chart_unit, status}.
        chart_value / chart_unit come from WORK_METRIC_REGISTRY when an entry
        exists for work_name (joined with the work's result JSONL on source_key);
        otherwise chart_value == vision_latency_s and chart_unit == "s".
        """
        sources, tasks, _ = self.load_tracker()
        registry_entry = WORK_METRIC_REGISTRY.get(work_name)
        work_results = {}
        if registry_entry:
            work_results = self.load_work_results().get(work_name) or {}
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

    def load_logs(self):
        """Return error tasks newest-first as [{filename, work_name, last_error, last_error_at}]."""
        sources, tasks, _ = self.load_tracker()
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

    def load_annotations(self):
        """Return {filename: record} from _annotations.jsonl. embedding stripped."""
        by_name = {}
        try:
            with open(self.annot_path, encoding="utf-8") as fh:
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
            log.warning("could not read %s: %s", self.annot_path, exc)
        return by_name

    def load_wiki(self):
        """Return {filename: record} from the environment's wiki.ndjson."""
        by_name = {}
        try:
            with open(self.wiki_path, encoding="utf-8") as fh:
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
            log.warning("could not read %s: %s", self.wiki_path, exc)
        return by_name

    def load_tags_index(self):
        """Return the raw tags_index.json object, or a minimal empty shape."""
        try:
            with open(self.tags_path, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            pass  # artifact not built yet -- silent by design
        except OSError as exc:
            log.warning("could not read %s: %s", self.tags_path, exc)
        except (ValueError, TypeError) as exc:
            log.warning("could not parse %s: %s", self.tags_path, exc)
        return {"total_screenshots": 0, "unique_tags": 0, "top_tags": [], "edges": []}

    def _thumb_path_for(self, filename):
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
        thumb_dir = os.path.abspath(self.thumb_dir)
        path = os.path.abspath(os.path.join(thumb_dir, stem + ".jpg"))
        if os.path.commonpath([thumb_dir, path]) != thumb_dir:
            return None
        return path if os.path.isfile(path) else None

    def find_original(self, filename, source_key=None):
        """Absolute path to the full-res original for a thumbnail filename, or None.

        Used by /thumb/<file>?original=1 so a thumbnail can be clicked through to
        its source image. Looked up via the annotation record's "filepath"."""
        if not filename:
            return None
        sources, _, _ = self.load_tracker()
        key = source_key if (source_key and source_key in sources) else None
        if key is None:
            key = next((k for k in sources if sources[k].get("filename") == filename), None)
        if key and os.path.isfile(key):
            return key
        rec = self.load_annotations().get(filename)
        path = rec.get("filepath") if rec else None
        if path and os.path.isfile(path):
            return path
        return None

    def build_overview(self, work_name="work1"):
        """Backlog status + ETA from the tracker.

        Reports how many pictures are still unprocessed and the estimated time
        left, derived from the speed of the most recently processed files.

          `processed` mirrors the backend's own "done" predicate (backend.py):
        a file counts as handled when it has a finished_at or processed_at stamp,
        so the backlog reflects the vision queue regardless of KB-layer stages.
        """
        sources, tasks, runs = self.load_tracker()
        telemetry = self.load_telemetry(work_name)
        results = self.load_work_results()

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
            extra["error_rate"] = (
                round(error_count / total_attempted, 3) if total_attempted else None
            )

        return {
            "environment": self.env_name,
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

    def build_timeline(
        self,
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
        annotations = self.load_annotations()
        sources, tasks, _ = self.load_tracker()
        results = self.load_work_results()
        work1_results = results.get("work1") or {}
        work2_results = results.get("work2") or {}
        wiki = self.load_wiki()
        task_by_source = {
            task.get("source_key"): task
            for task in tasks.values()
            if task.get("work_name") == "work1"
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
                    "has_thumb": self._thumb_path_for(name) is not None,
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

    def load_record(self, filename, source_key=None):
        """Return a full normalized record for a tracked source."""
        sources, tasks, _ = self.load_tracker()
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
        legacy = self.load_annotations().get(source.get("filename"), {})
        self.load_work_results()
        result = self._work_result("work1", source_key)
        output = result.get("output") or {}
        answer = output.get("answer") or legacy.get("caption") or ""
        ocr = (
            _work2_ocr_text(self._work_result("work2", source_key)) or legacy.get("OCR_text") or []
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

    def list_per_source_works(self):
        """Return names of enabled per_source works from the active config."""
        if not self.env_config:
            return []
        return [
            w["name"]
            for w in self.env_config.get("works", [])
            if w.get("enabled") and w.get("scope") == "per_source"
        ]


# The single instance the Handler reads through; main() populates it at startup.
DATA = ViewData()


def install(data):
    """Replace the module-level ViewData instance used by the server."""
    global DATA
    DATA = data


# ---------------------------------------------------------------------------
# Pure helpers (no paths, no config)
# ---------------------------------------------------------------------------


def _iso_to_epoch(iso_str):
    if not iso_str:
        return 0.0
    try:
        return datetime.fromisoformat(iso_str).timestamp()
    except (ValueError, TypeError):
        return 0.0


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

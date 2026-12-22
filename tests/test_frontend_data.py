"""Data-layer and API-route tests for frontend.py (issue #138).

Covers the module's entire data surface, which the operational-surface suite in
test_frontend.py deliberately leaves alone:

  * formatting helpers (``_iso_to_epoch``, ``_query_float``, ``_human_duration``,
    ``_truncate_ocr``, ``_redact_config``, ``_json_safe``);
  * the loaders (``load_telemetry``, ``load_logs``, ``load_annotations``,
    ``load_wiki``, ``load_tags_index``, ``load_work_results``,
    ``_backup_and_prune``) -- empty shape when the artifact is absent, real
    content when present;
  * the derived views (``build_overview``, ``_timeline_histogram``,
    ``build_timeline``, ``load_record``, ``_find_original``);
  * the API routes that serve them (``/api/record``, ``/api/timeline``,
    ``/thumb/``), over the same ephemeral ThreadingHTTPServer harness the
    existing suite uses -- no Ollama, no network.

Every test points the module-level artifact globals at a temp-dir fixture in
setUp, so the suite never touches the developer's real ``.workspace/``.
"""

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import frontend  # noqa: E402


def _tracker_payload(sources=None, tasks=None, runs=None):
    """A schema-3 tracker payload as tracker.py's writers emit it."""
    return {
        "schema_version": 3,
        "sources": sources or {},
        "tasks": tasks or {},
        "runs": runs or {},
    }


class TestFormattingHelpers(unittest.TestCase):
    """The pure formatting helpers behind the data surface."""

    def test_iso_to_epoch_valid(self):
        value = frontend._iso_to_epoch("2024-01-01T12:00:00+00:00")
        self.assertEqual(value, 1704110400.0)

    def test_iso_to_epoch_invalid_and_missing(self):
        self.assertEqual(frontend._iso_to_epoch("not-a-timestamp"), 0.0)
        self.assertEqual(frontend._iso_to_epoch(None), 0.0)
        self.assertEqual(frontend._iso_to_epoch(""), 0.0)

    def test_query_float_parses_valid_and_none_on_junk(self):
        self.assertEqual(frontend._query_float({"n": ["3.5"]}, "n"), 3.5)
        self.assertEqual(frontend._query_float({"n": ["7"]}, "n"), 7.0)
        self.assertIsNone(frontend._query_float({"n": ["junk"]}, "n"))
        self.assertIsNone(frontend._query_float({"n": ["" ]}, "n"))
        self.assertIsNone(frontend._query_float({}, "missing"))

    def test_query_float_none_on_non_finite(self):
        # float("inf") / float("nan") are parseable but must not poison a filter.
        self.assertIsNone(frontend._query_float({"n": ["inf"]}, "n"))
        self.assertIsNone(frontend._query_float({"n": ["nan"]}, "n"))

    def test_human_duration_buckets(self):
        self.assertEqual(frontend._human_duration(0), "0m")
        self.assertEqual(frontend._human_duration(90), "1m")
        self.assertEqual(frontend._human_duration(59 * 60), "59m")
        self.assertEqual(frontend._human_duration(60 * 60), "1h 0m")
        self.assertEqual(frontend._human_duration(2 * 3600 + 30 * 60), "2h 30m")
        self.assertEqual(frontend._human_duration(86400 + 3600), "1d 1h")
        self.assertEqual(frontend._human_duration(3 * 86400), "3d 0h")

    def test_truncate_ocr_caps_lines_and_line_length(self):
        lines = [f"line-{i}" for i in range(20)]
        out, truncated = frontend._truncate_ocr(lines)
        self.assertEqual(len(out), frontend.OCR_LINES_MAX)
        self.assertTrue(truncated)
        short, truncated = frontend._truncate_ocr([f"line-{i}" for i in range(3)])
        self.assertEqual(len(short), 3)
        self.assertFalse(truncated)
        # Oversized lines are capped at OCR_LINE_MAX.
        out, _ = frontend._truncate_ocr(["x" * 500])
        self.assertEqual(len(out[0]), frontend.OCR_LINE_MAX)
        # None and [] degrade to ([], False).
        self.assertEqual(frontend._truncate_ocr(None), ([], False))
        self.assertEqual(frontend._truncate_ocr([]), ([], False))

    def test_json_safe_coerces_paths_and_containers(self):
        value = frontend._json_safe({"p": Path("/data/shot.png"), "l": [Path("/x")], "s": "ok"})
        self.assertEqual(value, {"p": "/data/shot.png", "l": ["/x"], "s": "ok"})
        self.assertEqual(frontend._json_safe(5), 5)

    def test_redact_config_masks_secret_keys(self):
        config = {
            "api_key": "sk-live-123",
            "ollama_token": "tok",
            "db_secret": "shh",
            "vision_model": "llava",
            "TAG_LIST": "alpha beta gamma",
            "nested": {"api_key": "x"},
        }
        with mock.patch.object(frontend, "ENV_CONFIG", config):
            out = frontend._redact_config()
        self.assertEqual(out["api_key"], "***")
        self.assertEqual(out["ollama_token"], "***")
        self.assertEqual(out["db_secret"], "***")
        self.assertEqual(out["vision_model"], "llava")
        self.assertEqual(out["TAG_LIST"], "<3 tags>")
        # Non-secret keys pass through untouched (nested dicts are not walked).
        self.assertEqual(out["nested"], {"api_key": "x"})

    def test_redact_config_empty(self):
        with mock.patch.object(frontend, "ENV_CONFIG", None):
            self.assertEqual(frontend._redact_config(), {})


class FixtureMixin:
    """Point the module-level artifact globals at a temp-dir fixture."""

    def _fixture(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env_dir = Path(tmp.name) / "env"
        env_dir.mkdir(parents=True)
        thumbs = env_dir / "thumbnails"
        thumbs.mkdir()
        patches = [
            mock.patch.object(frontend, "TRACKER_PATH", str(env_dir / "_tracker.json")),
            mock.patch.object(frontend, "CONFIG_PATH", str(env_dir / "config.json")),
            mock.patch.object(frontend, "ANNOT_PATH", str(env_dir / "_annotations.jsonl")),
            mock.patch.object(frontend, "WIKI_PATH", str(env_dir / "wiki.ndjson")),
            mock.patch.object(frontend, "TAGS_PATH", str(env_dir / "tags_index.json")),
            mock.patch.object(frontend, "THUMB_DIR", str(thumbs)),
            mock.patch.object(frontend, "ENV_CONFIG", None),
            mock.patch.object(frontend, "CURRENT_ENV", "fixture-env"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return tmp, env_dir, thumbs


class _Clock:
    """A deterministic clock so _backup_and_prune produces distinct timestamps."""

    def __init__(self):
        self.n = 0

    def now(self, tz=None):
        self.n += 1
        return datetime(2024, 1, 1, 0, 0, self.n, tzinfo=timezone.utc)


class TestLoaders(FixtureMixin, unittest.TestCase):
    """The loaders: empty/None shape when the artifact is absent, real content when present."""

    def setUp(self):
        self._fixture()

    def _write(self, path, text):
        Path(path).write_text(text, encoding="utf-8")

    def test_load_tracker_empty_when_absent(self):
        sources, tasks, runs = frontend.load_tracker()
        self.assertEqual(sources, {})
        self.assertEqual(tasks, {})
        self.assertEqual(runs, {})

    def test_load_work_results_skips_when_unconfigured(self):
        self.assertEqual(frontend.load_work_results(), {})

    def test_load_work_results_reads_latest_by_source_key(self):
        env_dir = Path(frontend.TRACKER_PATH).parent
        work2 = env_dir / "work2.jsonl"
        lines = [
            json.dumps({"source_key": "a", "output": {"text": "old"}}),
            "not-json",  # corrupt lines are skipped
            json.dumps({"source_key": "a", "output": {"text": "new"}}),  # latest wins
            json.dumps({"output": {"text": "no source key"}}),
            json.dumps({"source_key": "b", "output": {"text": "b"}}),
        ]
        self._write(work2, "\n".join(lines) + "\n")
        config = {
            "env_dir": env_dir,
            "works": [
                {"name": "work2", "output": "jsonl", "result_file": "work2.jsonl"},
                {"name": "work3", "output": "files"},  # non-jsonl output is skipped
                {"name": "work4", "output": "jsonl"},  # no result_file is skipped
            ],
        }
        with mock.patch.object(frontend, "ENV_CONFIG", config):
            results = frontend.load_work_results()
        self.assertEqual(set(results), {"work2"})  # only the jsonl work with a result_file
        self.assertEqual(results["work2"]["a"]["output"]["text"], "new")
        self.assertEqual(results["work2"]["b"]["output"]["text"], "b")

    def test_load_work_results_missing_file_yields_empty(self):
        env_dir = Path(frontend.TRACKER_PATH).parent
        config = {
            "env_dir": env_dir,
            "works": [{"name": "work2", "output": "jsonl", "result_file": "absent.jsonl"}],
        }
        with mock.patch.object(frontend, "ENV_CONFIG", config):
            self.assertEqual(frontend.load_work_results(), {"work2": {}})

    def test_load_annotations_empty_when_absent_and_strips_embedding(self):
        self.assertEqual(frontend.load_annotations(), {})
        ann = Path(frontend.ANNOT_PATH)
        ann.write_text(
            "\n".join(
                [
                    json.dumps({"filename": "a.png", "caption": "cap a", "embedding_vector": [0.1]}),
                    "corrupt line",
                    "",
                    json.dumps({"caption": "no filename"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        out = frontend.load_annotations()
        self.assertEqual(out["a.png"]["caption"], "cap a")
        self.assertNotIn("embedding_vector", out["a.png"])
        self.assertEqual(out["unknown"]["caption"], "no filename")

    def test_load_wiki_empty_when_absent(self):
        self.assertEqual(frontend.load_wiki(), {})

    def test_load_wiki_parses_records(self):
        wiki = Path(frontend.WIKI_PATH)
        wiki.write_text(
            "\n".join(
                [
                    json.dumps({"filename": "a.png", "summary": "s1"}),
                    "corrupt",
                    json.dumps({"sid": "sid-9", "summary": "s2"}),  # no filename -> sid key
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        out = frontend.load_wiki()
        self.assertEqual(out["a.png"]["summary"], "s1")
        self.assertEqual(out["unknown-sid-9"]["summary"], "s2")

    def test_load_tags_index_absent_yields_empty_shape(self):
        self.assertEqual(
            frontend.load_tags_index(),
            {"total_screenshots": 0, "unique_tags": 0, "top_tags": [], "edges": []},
        )

    def test_load_tags_index_parses_content(self):
        tags = Path(frontend.TAGS_PATH)
        tags.write_text(json.dumps({"total_screenshots": 2, "unique_tags": 1, "top_tags": ["x"], "edges": []}), encoding="utf-8")
        out = frontend.load_tags_index()
        self.assertEqual(out["total_screenshots"], 2)
        self.assertEqual(out["top_tags"], ["x"])

    def test_load_tags_index_corrupt_falls_back_to_empty_shape(self):
        Path(frontend.TAGS_PATH).write_text("{not json", encoding="utf-8")
        self.assertEqual(frontend.load_tags_index()["total_screenshots"], 0)

    def test_load_telemetry_absent_tracker(self):
        self.assertEqual(frontend.load_telemetry(), [])

    def test_load_telemetry_filters_and_sorts(self):
        sources = {
            "/src/a.png": {"filename": "a.png"},
            "/src/b.png": {"filename": "b.png"},
        }
        tasks = {
            "a": {
                "work_name": "work1",
                "status": "finished",
                "source_key": "/src/a.png",
                "worker_started_at": "2024-01-01T00:00:00+00:00",
                "worker_finished_at": "2024-01-01T00:00:10+00:00",  # earliest finished first
            },
            "b": {
                "work_name": "work1",
                "status": "finished",
                "source_key": "/src/b.png",
                "worker_started_at": "2024-01-01T00:01:00+00:00",
                "worker_finished_at": "2024-01-01T00:02:00+00:00",
            },
            "c": {
                "work_name": "work1",
                "status": "error",  # not finished -> excluded
                "source_key": "/src/a.png",
            },
            "d": {
                "work_name": "work2",  # other work -> excluded
                "status": "finished",
                "source_key": "/src/a.png",
                "worker_started_at": "2024-01-01T00:00:00+00:00",
                "worker_finished_at": "2024-01-01T00:01:00+00:00",
            },
        }
        Path(frontend.TRACKER_PATH).write_text(
            json.dumps(_tracker_payload(sources=sources, tasks=tasks)), encoding="utf-8"
        )
        rows = frontend.load_telemetry("work1")
        self.assertEqual([r["source_key"] for r in rows], ["/src/a.png", "/src/b.png"])
        self.assertEqual(rows[0]["filename"], "a.png")
        self.assertEqual(rows[0]["chart_value"], rows[0]["vision_latency_s"])
        self.assertEqual(rows[0]["chart_unit"], "s")
        self.assertEqual(rows[0]["status"], "ok")

    def test_load_telemetry_uses_registry_for_work2(self):
        sources = {"/src/a.png": {"filename": "a.png"}}
        tasks = {
            "a": {
                "work_name": "work2",
                "status": "finished",
                "source_key": "/src/a.png",
                "worker_started_at": "2024-01-01T00:00:00+00:00",
                "worker_finished_at": "2024-01-01T00:00:02+00:00",
            }
        }
        Path(frontend.TRACKER_PATH).write_text(
            json.dumps(_tracker_payload(sources=sources, tasks=tasks)), encoding="utf-8"
        )
        env_dir = Path(frontend.TRACKER_PATH).parent
        work2 = env_dir / "work2.jsonl"
        work2.write_text(
            json.dumps({"source_key": "/src/a.png", "output": {"text": "l1\nl2\nl3"}}),
            encoding="utf-8",
        )
        config = {
            "env_dir": env_dir,
            "works": [{"name": "work2", "output": "jsonl", "result_file": "work2.jsonl"}],
        }
        with mock.patch.object(frontend, "ENV_CONFIG", config):
            rows = frontend.load_telemetry("work2")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["chart_value"], 3, "work2 chart_value is the OCR line count")
        self.assertEqual(rows[0]["chart_unit"], "lines")
        self.assertEqual(rows[0]["vision_latency_s"], 2.0)

    def test_load_logs_empty_when_absent_and_orders_newest_first(self):
        self.assertEqual(frontend.load_logs(), [])
        sources = {"/src/a.png": {"filename": "a.png"}, "/src/b.png": {"filename": "b.png"}}
        tasks = {
            "a": {
                "status": "error",
                "work_name": "work1",
                "source_key": "/src/a.png",
                "last_error": "boom a",
                "last_error_at": "2024-01-01T00:00:00+00:00",
            },
            "b": {
                "status": "error",
                "work_name": "work2",
                "source_key": "/src/b.png",
                "last_error": "boom b",
                "last_error_at": "2024-06-01T00:00:00+00:00",
            },
            "c": {"status": "finished", "work_name": "work1"},  # not an error -> excluded
        }
        Path(frontend.TRACKER_PATH).write_text(
            json.dumps(_tracker_payload(sources=sources, tasks=tasks)), encoding="utf-8"
        )
        rows = frontend.load_logs()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["filename"], "b.png")  # newest first
        self.assertEqual(rows[1]["filename"], "a.png")
        self.assertEqual(rows[0]["last_error"], "boom b")

    def test_backup_and_prune_keeps_five_newest(self):
        cfg = Path(frontend.CONFIG_PATH)
        cfg.write_text("{}", encoding="utf-8")
        # A deterministic clock gives each call a distinct timestamped name; the
        # prune then keeps exactly the five newest by mtime.
        with mock.patch.object(frontend, "datetime", _Clock()):
            for _ in range(7):
                frontend._backup_and_prune(cfg)
        baks = sorted(Path(frontend.CONFIG_PATH).parent.glob("config.json.*.bak"))
        self.assertEqual(len(baks), 5)
        self.assertEqual(
            [p.name for p in baks],
            [f"config.json.20240101T00000{i}Z.bak" for i in range(3, 8)],
        )
        self.assertEqual(cfg.read_text(encoding="utf-8"), "{}")

    def test_backup_and_prune_noop_when_config_absent(self):
        # Missing config: no backup is made and nothing raises.
        frontend._backup_and_prune(frontend.CONFIG_PATH)
        self.assertEqual(list(Path(frontend.TRACKER_PATH).parent.glob("config.json.*.bak")), [])


class TestDerivedViews(FixtureMixin, unittest.TestCase):
    """build_overview / _timeline_histogram / build_timeline / load_record / _find_original."""

    def setUp(self):
        self._fixture()

    def _tracker(self, sources, tasks):
        Path(frontend.TRACKER_PATH).write_text(
            json.dumps(_tracker_payload(sources=sources, tasks=tasks)), encoding="utf-8"
        )

    def test_build_overview_counts_and_eta(self):
        sources = {
            "/src/a.png": {"filename": "a.png"},
            "/src/b.png": {"filename": "b.png"},
            "/src/c.png": {"filename": "c.png", "missing": True},  # missing sources excluded
        }
        tasks = {
            "a": {
                "work_name": "work1",
                "status": "finished",
                "source_key": "/src/a.png",
                "worker_started_at": "2024-01-01T00:00:00+00:00",
                "worker_finished_at": "2024-01-01T00:00:02+00:00",
            },
            "e": {
                "work_name": "work1",
                "status": "error",
                "source_key": "/src/c.png",  # missing source -> not counted
            },
        }
        self._tracker(sources, tasks)
        ov = frontend.build_overview("work1")
        self.assertEqual(ov["environment"], "fixture-env")
        self.assertEqual(ov["total"], 2)
        self.assertEqual(ov["processed"], 1)
        self.assertEqual(ov["remaining"], 1)
        self.assertEqual(ov["avg_latency_s"], 2.0)
        self.assertTrue(ov["has_speed"])
        self.assertEqual(ov["speed_window"], 1)
        self.assertEqual(ov["eta_seconds"], 2)
        self.assertEqual(ov["eta_human"], "0m")
        self.assertTrue(ov["projected_finish_iso"])

    def test_build_overview_no_speed_without_finished_tasks(self):
        self._tracker({}, {})
        ov = frontend.build_overview("work1")
        self.assertEqual(ov["total"], 0)
        self.assertEqual(ov["processed"], 0)
        self.assertEqual(ov["remaining"], 0)
        self.assertFalse(ov["has_speed"])
        self.assertEqual(ov["avg_latency_s"], 0.0)
        self.assertEqual(ov["eta_human"], "0m")
        self.assertEqual(ov["projected_finish_iso"], "")

    def test_build_overview_work2_extras(self):
        sources = {"/src/a.png": {"filename": "a.png"}, "/src/b.png": {"filename": "b.png"}}
        tasks = {
            "a": {
                "work_name": "work2",
                "status": "finished",
                "source_key": "/src/a.png",
                "worker_started_at": "2024-01-01T00:00:00+00:00",
                "worker_finished_at": "2024-01-01T00:00:02+00:00",
            },
            "b": {
                "work_name": "work2",
                "status": "error",
                "source_key": "/src/b.png",
            },
        }
        self._tracker(sources, tasks)
        env_dir = Path(frontend.TRACKER_PATH).parent
        work2 = env_dir / "work2.jsonl"
        work2.write_text(json.dumps({"source_key": "/src/a.png", "output": {"text": ""}}), encoding="utf-8")
        config = {
            "env_dir": env_dir,
            "works": [{"name": "work2", "output": "jsonl", "result_file": "work2.jsonl"}],
        }
        with mock.patch.object(frontend, "ENV_CONFIG", config):
            ov = frontend.build_overview("work2")
        self.assertEqual(ov["empty_result_rate"], 1.0)
        self.assertEqual(ov["error_rate"], 0.5)  # 1 error of 2 attempted

    def test_timeline_histogram_empty_and_stable(self):
        domain_min, domain_max, buckets = frontend._timeline_histogram([])
        self.assertIsNone(domain_min)
        self.assertIsNone(domain_max)
        self.assertEqual(buckets, [])

        # A degenerate domain (all values identical) collapses to one bucket.
        domain_min, domain_max, buckets = frontend._timeline_histogram([5.0, 5.0])
        self.assertEqual((domain_min, domain_max), (5.0, 5.0))
        self.assertEqual(len(buckets), 1)
        self.assertEqual(buckets[0]["count"], 2)

        # Non-finite values are dropped; bucket count is stable and totals match.
        domain_min, domain_max, buckets = frontend._timeline_histogram(
            [float("nan"), 1.0, 2.0, 3.0], bucket_count=4
        )
        self.assertEqual((domain_min, domain_max), (1.0, 3.0))
        self.assertEqual(len(buckets), 4)
        self.assertEqual(sum(b["count"] for b in buckets), 3)

    def test_build_timeline_rows_and_filters(self):
        sources = {
            "/src/a.png": {"filename": "a.png", "modified_at": "2024-01-02T00:00:00+00:00"},
            "/src/b.png": {"filename": "b.png", "modified_at": "2024-01-03T00:00:00+00:00"},
            "/src/c.png": {"filename": "c.png", "modified_at": "", "missing": True},
        }
        tasks = {
            "a": {
                "work_name": "work1",
                "status": "finished",
                "source_key": "/src/a.png",
                "worker_started_at": "2024-01-01T00:00:00+00:00",
                "worker_finished_at": "2024-01-01T00:00:02+00:00",
            }
        }
        self._tracker(sources, tasks)
        ann = Path(frontend.ANNOT_PATH)
        ann.write_text(
            json.dumps(
                {
                    "filename": "a.png",
                    "caption": "a caption",
                    "tags": ["cat"],
                    "quality_score": 5,
                    "entities": ["e"],
                }
            ),
            encoding="utf-8",
        )
        env_dir = Path(frontend.TRACKER_PATH).parent
        (env_dir / "work1.jsonl").write_text(
            json.dumps({"source_key": "/src/a.png", "output": {"answer": "a answer"}}),
            encoding="utf-8",
        )
        (env_dir / "work2.jsonl").write_text(
            json.dumps({"source_key": "/src/a.png", "output": {"text": "ocr line"}}),
            encoding="utf-8",
        )
        config = {
            "env_dir": env_dir,
            "works": [
                {"name": "work1", "output": "jsonl", "result_file": "work1.jsonl"},
                {"name": "work2", "output": "jsonl", "result_file": "work2.jsonl"},
            ],
        }
        with mock.patch.object(frontend, "ENV_CONFIG", config):
            tl = frontend.build_timeline()
            self.assertEqual(tl["total_rows"], 2)  # missing source excluded
            self.assertEqual([r["filename"] for r in tl["rows"]], ["b.png", "a.png"])
            row_a = tl["rows"][1]
            self.assertEqual(row_a["status"], "ok")  # finished task maps to ok
            self.assertEqual(row_a["answer"], "a answer")
            self.assertEqual(row_a["tags"], ["cat"])
            self.assertEqual(row_a["ocr_text"], ["ocr line"])
            self.assertFalse(row_a["ocr_truncated"])
            self.assertEqual(row_a["quality"], 5)
            self.assertEqual(row_a["telem_latency_s"], 2.0)

            # query filter is case-insensitive on the answer.
            tl = frontend.build_timeline(query="A ANSWER")
            self.assertEqual(tl["shown"], 1)
            self.assertEqual(tl["rows"][0]["filename"], "a.png")

            # tag filter keeps only tagged rows.
            tl = frontend.build_timeline(tag_filter="cat")
            self.assertEqual(tl["shown"], 1)
            tl = frontend.build_timeline(tag_filter="dog")
            self.assertEqual(tl["shown"], 0)

            # mtime range filter keeps only rows inside the window (a.png is Jan 2,
            # b.png is Jan 3 -- a Jan 2-only window therefore keeps just a.png).
            lo = frontend._iso_to_epoch("2024-01-02T00:00:00+00:00")
            hi = frontend._iso_to_epoch("2024-01-02T23:59:59+00:00")
            tl = frontend.build_timeline(mtime_from=lo, mtime_to=hi)
            self.assertEqual(tl["shown"], 1)
            self.assertEqual(tl["rows"][0]["filename"], "a.png")

            # window_limit outside the allowlist falls back to the default.
            tl = frontend.build_timeline(window_limit=999)
            self.assertEqual(tl["total_rows"], 2)

            # limit/offset page the rows.
            tl = frontend.build_timeline(limit=1, offset=1)
            self.assertEqual(tl["shown"], 1)
            self.assertEqual(tl["rows"][0]["filename"], "a.png")
            self.assertFalse(tl["has_more"])

    def test_load_record_found_and_missing(self):
        sources = {"/src/a.png": {"filename": "a.png", "modified_at": "2024-01-01T00:00:00+00:00"}}
        tasks = {
            "a": {
                "work_name": "work1",
                "status": "finished",
                "source_key": "/src/a.png",
                "worker_started_at": "2024-01-01T00:00:00+00:00",
                "worker_finished_at": "2024-01-01T00:00:02+00:00",
            }
        }
        self._tracker(sources, tasks)
        ann = Path(frontend.ANNOT_PATH)
        ann.write_text(json.dumps({"filename": "a.png", "caption": "cap", "tags": ["t"]}), encoding="utf-8")
        env_dir = Path(frontend.TRACKER_PATH).parent
        (env_dir / "work1.jsonl").write_text(
            json.dumps({"source_key": "/src/a.png", "output": {"answer": "ans"}}), encoding="utf-8"
        )
        config = {
            "env_dir": env_dir,
            "works": [{"name": "work1", "output": "jsonl", "result_file": "work1.jsonl"}],
        }
        with mock.patch.object(frontend, "ENV_CONFIG", config):
            rec = frontend.load_record("a.png")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["filename"], "a.png")
        self.assertEqual(rec["original_path"], "/src/a.png")
        self.assertEqual(rec["answer"], "ans")
        self.assertEqual(rec["tags"], ["t"])
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["telem_latency_s"], 2.0)

        # A filename that is not tracked yields None.
        self.assertIsNone(frontend.load_record("nope.png"))

    def test_find_original_via_source_key_annotation_and_miss(self):
        self.assertIsNone(frontend._find_original(None))
        self.assertIsNone(frontend._find_original("ghost.png"))

        # Annotation filepath fallback.
        env_dir = Path(frontend.TRACKER_PATH).parent
        orig = env_dir / "real.png"
        orig.write_bytes(b"img")
        ann = Path(frontend.ANNOT_PATH)
        ann.write_text(json.dumps({"filename": "real.png", "filepath": str(orig)}), encoding="utf-8")
        self.assertEqual(frontend._find_original("real.png"), str(orig))

        # Tracker source_key lookup wins when the key is known.
        sources = {str(orig): {"filename": "real.png"}}
        self._tracker(sources, {})
        self.assertEqual(frontend._find_original("real.png"), str(orig))
        # An explicit source_key that is present in the registry is used directly.
        self.assertEqual(frontend._find_original("whatever", str(orig)), str(orig))
        # A source_key absent from the registry falls back to the filename scan.
        self.assertEqual(frontend._find_original("real.png", "/no/such/key"), str(orig))

    def test_thumb_path_for_absent_file(self):
        thumbs = Path(frontend.THUMB_DIR)
        self.assertIsNone(frontend._thumb_path_for("shot-1.png"))
        (thumbs / "shot-1.jpg").write_bytes(b"jpg")
        self.assertEqual(frontend._thumb_path_for("shot-1.png"), str(thumbs / "shot-1.jpg"))


class TestApiRoutes(FixtureMixin, unittest.TestCase):
    """The /api/record, /api/timeline and /thumb/ routes over an ephemeral server."""

    def setUp(self):
        self._fixture()
        self.server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def _request(self, path, method="GET", body=None, token=None):
        req = urllib.request.Request(self.base + path, method=method)
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        if body is not None:
            req.data = json.dumps(body).encode("utf-8")
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as err:
            with err:
                raw = err.read()
            return err.code, raw, err.headers.get("Content-Type", "")
        return 200, raw, ctype

    def _json(self, path, method="GET", body=None, token=None):
        status, raw, _ = self._request(path, method=method, body=body, token=token)
        return status, json.loads(raw.decode("utf-8"))

    def _tracker(self, sources, tasks):
        Path(frontend.TRACKER_PATH).write_text(
            json.dumps(_tracker_payload(sources=sources, tasks=tasks)), encoding="utf-8"
        )

    # --- /api/record ------------------------------------------------------

    def test_record_route_400_without_filename(self):
        status, body = self._json("/api/record")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "filename required")

    def test_record_route_404_for_untracked_filename(self):
        status, body = self._json("/api/record?filename=ghost.png")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not found")

    def test_record_route_200_with_record(self):
        sources = {"/src/a.png": {"filename": "a.png", "modified_at": "2024-01-01T00:00:00+00:00"}}
        self._tracker(sources, {})
        status, body = self._json("/api/record?filename=a.png")
        self.assertEqual(status, 200)
        self.assertEqual(body["filename"], "a.png")
        self.assertEqual(body["source_key"], "/src/a.png")
        self.assertEqual(body["original_path"], "/src/a.png")

    def test_record_route_respects_source_key(self):
        sources = {"/src/a.png": {"filename": "a.png"}, "/src/b.png": {"filename": "b.png"}}
        self._tracker(sources, {})
        # An untracked filename resolves via an explicit source_key.
        status, body = self._json("/api/record?filename=x.png&source_key=%2Fsrc%2Fa.png")
        self.assertEqual(status, 200)
        self.assertEqual(body["source_key"], "/src/a.png")

    # --- /api/timeline ----------------------------------------------------

    def test_timeline_route_defaults(self):
        sources = {"/src/a.png": {"filename": "a.png", "modified_at": "2024-01-01T00:00:00+00:00"}}
        self._tracker(sources, {})
        status, body = self._json("/api/timeline")
        self.assertEqual(status, 200)
        self.assertEqual(body["total_rows"], 1)
        self.assertEqual(body["shown"], 1)
        self.assertEqual(body["rows"][0]["filename"], "a.png")
        self.assertFalse(body["has_more"])

    def test_timeline_route_junk_params_fall_back_to_defaults(self):
        sources = {"/src/a.png": {"filename": "a.png", "modified_at": "2024-01-01T00:00:00+00:00"}}
        self._tracker(sources, {})
        # Junk limit/offset/window fall back; the route still answers 200.
        status, body = self._json(
            "/api/timeline?limit=junk&offset=junk&window=junk"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["shown"], 1)
        self.assertEqual(body["total_rows"], 1)

    def test_timeline_route_window_outside_allowlist_uses_default(self):
        sources = {"/src/a.png": {"filename": "a.png", "modified_at": "2024-01-01T00:00:00+00:00"}}
        self._tracker(sources, {})
        status, body = self._json("/api/timeline?window=7")
        self.assertEqual(status, 200)
        self.assertEqual(body["total_rows"], 1)

    def test_timeline_route_mtime_reversed_swapped(self):
        sources = {
            "/src/a.png": {"filename": "a.png", "modified_at": "2024-01-02T00:00:00+00:00"},
            "/src/b.png": {"filename": "b.png", "modified_at": "2024-06-02T00:00:00+00:00"},
        }
        self._tracker(sources, {})
        lo = frontend._iso_to_epoch("2024-01-01T00:00:00+00:00")
        hi = frontend._iso_to_epoch("2024-12-31T00:00:00+00:00")
        # Reversed bounds must be swapped by the route, not dropped.
        status, body = self._json(
            f"/api/timeline?mtime_from={hi}&mtime_to={lo}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["shown"], 2)
        # Only one bound present: both are dropped (no filtering applied).
        status, body = self._json(f"/api/timeline?mtime_from={lo}")
        self.assertEqual(status, 200)
        self.assertEqual(body["shown"], 2)
        status, body = self._json(f"/api/timeline?mtime_to={hi}")
        self.assertEqual(status, 200)
        self.assertEqual(body["shown"], 2)

    def test_timeline_route_junk_mtime_falls_back(self):
        sources = {"/src/a.png": {"filename": "a.png", "modified_at": "2024-01-01T00:00:00+00:00"}}
        self._tracker(sources, {})
        status, body = self._json("/api/timeline?mtime_from=abc&mtime_to=def")
        self.assertEqual(status, 200)
        self.assertEqual(body["shown"], 1)

    # --- /thumb/ -----------------------------------------------------------

    def test_thumb_route_404_when_thumbnail_absent(self):
        status, body, _ = self._request("/thumb/ghost.jpg")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "thumb not generated")

    def test_thumb_route_serves_thumbnail(self):
        thumbs = Path(frontend.THUMB_DIR)
        (thumbs / "shot-1.jpg").write_bytes(b"\xff\xd8jpeg")
        status, raw, ctype = self._request("/thumb/shot-1.jpg")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"\xff\xd8jpeg")
        self.assertIn("image/jpeg", ctype)

    def test_thumb_route_traversal_cannot_escape_thumb_dir(self):
        # Issue #83 (CWE-22) regression guard: a ../ traversal or absolute path
        # must never serve a file outside THUMB_DIR.
        env_dir = Path(frontend.TRACKER_PATH).parent
        (env_dir / "secret.jpg").write_bytes(b"secret")
        for bad in ("../secret.jpg", "..%2Fsecret.jpg", "..\\secret.jpg", "....//secret.jpg"):
            status, _, _ = self._request("/thumb/" + bad)
            self.assertEqual(status, 404, bad)
        # An absolute path is refused too.
        status, _, _ = self._request("/thumb/" + urllib.parse.quote(str(env_dir / "secret.jpg")))
        self.assertEqual(status, 404)

    def test_thumb_route_original_serves_source_when_found(self):
        env_dir = Path(frontend.TRACKER_PATH).parent
        orig = env_dir / "real.png"
        orig.write_bytes(b"original-bytes")
        sources = {str(orig): {"filename": "real.png"}}
        self._tracker(sources, {})
        status, raw, ctype = self._request("/thumb/real.png?original=1")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"original-bytes")

    def test_thumb_route_original_404_when_missing(self):
        status, body, _ = self._request("/thumb/ghost.png?original=1")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "original not found")

    # --- remaining API routes ------------------------------------------------

    def test_overview_works_config_tags_logs_routes(self):
        status, body = self._json("/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(body["environment"], "fixture-env")

        status, body = self._json("/api/works")
        self.assertEqual(status, 200)
        self.assertEqual(body, [])  # no ENV_CONFIG -> no per-source works

        status, body = self._json("/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(body["config"], {})  # no ENV_CONFIG -> empty redacted config

        status, body = self._json("/api/tags")
        self.assertEqual(status, 200)
        self.assertEqual(body["total_screenshots"], 0)  # absent tags index -> empty shape

        status, body = self._json("/api/logs")
        self.assertEqual(status, 200)
        self.assertEqual(body, [])  # absent tracker -> no error rows

        status, body = self._json("/api/telemetry")
        self.assertEqual(status, 200)
        self.assertEqual(body, [])

    def test_unknown_api_route_404(self):
        status, body = self._json("/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "unknown route")


if __name__ == "__main__":
    unittest.main()

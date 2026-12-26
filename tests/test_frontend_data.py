"""Data-surface tests for frontend.py / viewdata.py (issue #138).

The WebUI's whole data surface is the ``/api/*`` routes plus ``/thumb/``; the
payloads are built by the loaders / view-model builders in ``viewdata.py`` (a
``ViewData`` instance reachable as ``viewdata.DATA``) and the formatting /
redaction helpers split between ``viewdata`` and ``frontend``. These tests cover:

  * the pure formatting helpers and the config redaction / JSON-safety helpers;
  * the loaders against fixture artifacts in a temp dir (absent -> empty,
    present -> parsed);
  * ``build_overview`` / ``build_timeline`` / ``load_record`` over a small
    tracker + results fixture;
  * the HTTP routes through a real ``ThreadingHTTPServer`` on an ephemeral port,
    including the edge cases (missing filename -> 400, unknown -> 404, junk query
    parameters fall back, reversed mtime range is swapped, a lone mtime bound is
    dropped, path traversal can never escape the thumbnail directory).

Hermetic: no Ollama, no network, no dependence on the repo's real artifacts --
every path lives under a ``TemporaryDirectory`` and a fresh ``ViewData`` is
installed over ``viewdata.DATA`` for the duration of each test.
"""

import json
import math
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
import tracker  # noqa: E402
import viewdata  # noqa: E402

EMPTY_TAGS = {"total_screenshots": 0, "unique_tags": 0, "top_tags": [], "edges": []}


def _iso(day, hour=0, second=0):
    return datetime(2024, 1, day, hour, 0, second, tzinfo=timezone.utc).isoformat()


def _epoch(day, hour=0):
    return datetime(2024, 1, day, hour, 0, 0, tzinfo=timezone.utc).timestamp()


def _write_jsonl(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write((rec if isinstance(rec, str) else json.dumps(rec)) + "\n")


class _Env:
    """A fixture environment under a temp dir plus a populated ViewData.

    Sources (all real files so the original-image lookup can succeed):
      a.png  mtime 2024-01-01  work1 finished (5s)  work2 finished  answer from result
      b.png  mtime 2024-01-02  work1 error                          answer from annotation
      c.png  mtime 2024-01-03  work1 running                        no answer
      gone.png (missing)       must be invisible everywhere
    """

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.src = self.tmp / "src"
        self.src.mkdir()
        self.thumbs = self.tmp / "thumbs"
        self.thumbs.mkdir()
        self.keys = {}
        for name in ("a.png", "b.png", "c.png"):
            (self.src / name).write_bytes(b"\x89PNG-" + name.encode())
            self.keys[name] = str(self.src / name)
        self.keys["gone.png"] = str(self.src / "gone.png")  # never created on disk

        sources = {
            self.keys["a.png"]: {"filename": "a.png", "modified_at": _iso(1)},
            self.keys["b.png"]: {"filename": "b.png", "modified_at": _iso(2)},
            self.keys["c.png"]: {"filename": "c.png", "modified_at": _iso(3)},
            self.keys["gone.png"]: {
                "filename": "gone.png",
                "modified_at": _iso(4),
                "missing": True,
            },
        }
        tasks = {
            "t-a1": {
                "source_key": self.keys["a.png"],
                "work_name": "work1",
                "status": "finished",
                "worker_started_at": _iso(1, 10),
                "worker_finished_at": _iso(1, 10, 5),
            },
            "t-a2": {
                "source_key": self.keys["a.png"],
                "work_name": "work2",
                "status": "finished",
                "worker_started_at": _iso(1, 11),
                "worker_finished_at": _iso(1, 11, 2),
            },
            "t-b1": {
                "source_key": self.keys["b.png"],
                "work_name": "work1",
                "status": "error",
                "last_error": "boom",
                "last_error_at": _iso(2, 9),
            },
            "t-c1": {
                "source_key": self.keys["c.png"],
                "work_name": "work1",
                "status": "running",
                "worker_started_at": _iso(3, 8),
            },
        }
        self.tracker_path = self.tmp / "_tracker.json"
        self.tracker_path.write_text(
            json.dumps(
                {
                    "schema_version": tracker.SCHEMA_VERSION,
                    "sources": sources,
                    "tasks": tasks,
                    "runs": {},
                }
            ),
            encoding="utf-8",
        )

        _write_jsonl(
            self.tmp / "work1.jsonl",
            [
                {"source_key": self.keys["a.png"], "output": {"answer": "A cat on a sofa"}},
                "not json at all",
                {"no_source_key": True},
            ],
        )
        _write_jsonl(
            self.tmp / "work2.jsonl",
            [{"source_key": self.keys["a.png"], "output": {"text": ["line one", "line two"]}}],
        )
        _write_jsonl(
            self.tmp / "_annotations.jsonl",
            [
                {
                    "filename": "b.png",
                    "caption": "legacy dog",
                    "tags": ["dog", "pet"],
                    "OCR_text": ["legacy ocr"],
                    "quality_score": 0.75,
                    "entities": ["Rex"],
                    "embedding_vector": [0.1, 0.2],
                },
                "",
                "{ broken",
                {"filename": "a.png", "tags": ["cat", "pet"], "filepath": self.keys["a.png"]},
                {"caption": "nameless"},
            ],
        )
        _write_jsonl(
            self.tmp / "wiki.ndjson",
            [{"filename": "a.png", "sid": 1}, {"sid": 7}, "oops"],
        )
        (self.tmp / "tags_index.json").write_text(
            json.dumps({"total_screenshots": 3, "unique_tags": 3, "top_tags": [["pet", 2]]}),
            encoding="utf-8",
        )
        (self.thumbs / "a.jpg").write_bytes(b"JPEG-a")
        (self.tmp / "secret.jpg").write_bytes(b"TOP-SECRET")

        self.env_config = {
            "env_dir": self.tmp,
            "works": [
                {
                    "name": "work1",
                    "enabled": True,
                    "scope": "per_source",
                    "output": "jsonl",
                    "result_file": "work1.jsonl",
                },
                {
                    "name": "work2",
                    "enabled": True,
                    "scope": "per_source",
                    "output": "jsonl",
                    "result_file": "work2.jsonl",
                },
                {"name": "work3", "enabled": True, "scope": "global", "output": "jsonl"},
                {"name": "work4", "enabled": False, "scope": "per_source", "output": "jsonl"},
            ],
            "OLLAMA_API_KEY": "sekrit",
            "auth_token": "sekrit2",
            "client_secret": "sekrit3",
            "TAG_LIST": "one two three four",
            "vision_model": "llava",
            "source_dir": self.src,
            "nested": {"path": self.tmp, "list": [self.src, 1]},
        }
        self.data = viewdata.ViewData(env_name="test-env", env_config=self.env_config)
        self.data.tracker_path = str(self.tracker_path)
        self.data.config_path = str(self.tmp / "config.json")
        self.data.annot_path = str(self.tmp / "_annotations.jsonl")
        self.data.wiki_path = str(self.tmp / "wiki.ndjson")
        self.data.tags_path = str(self.tmp / "tags_index.json")
        self.data.thumb_dir = str(self.thumbs)


class _EnvTestCase(unittest.TestCase):
    """Base: temp fixture env + fresh ViewData installed over viewdata.DATA."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = _Env(tmp.name)
        self.data = self.env.data
        patcher = mock.patch.object(viewdata, "DATA", self.data)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestFormattingHelpers(unittest.TestCase):
    def test_iso_to_epoch_valid(self):
        self.assertEqual(viewdata._iso_to_epoch("2024-01-01T00:00:00+00:00"), _epoch(1))

    def test_iso_to_epoch_invalid_or_missing_is_zero(self):
        for bad in ("not-a-date", "", None, 12345, "2024-13-45"):
            self.assertEqual(viewdata._iso_to_epoch(bad), 0.0, repr(bad))

    def test_query_float_parses_and_rejects_junk(self):
        self.assertEqual(frontend._query_float({"k": ["1.5"]}, "k"), 1.5)
        self.assertEqual(frontend._query_float({"k": ["-3"]}, "k"), -3.0)
        for bad in (["abc"], [""], ["nan"], ["inf"], ["-inf"]):
            self.assertIsNone(frontend._query_float({"k": bad}, "k"), bad)
        self.assertIsNone(frontend._query_float({}, "k"), "absent key")

    def test_human_duration_bucket_boundaries(self):
        cases = {
            0: "0m",
            59: "0m",  # sub-minute floors to 0 minutes
            60: "1m",
            3599: "59m",
            3600: "1h 0m",
            3660: "1h 1m",
            86399: "23h 59m",
            86400: "1d 0h",
            90000: "1d 1h",
        }
        for seconds, expected in cases.items():
            self.assertEqual(viewdata._human_duration(seconds), expected, seconds)

    def test_human_duration_rounds_fractional_seconds(self):
        self.assertEqual(viewdata._human_duration(59.6), "1m")

    def test_truncate_ocr_limits_lines_and_line_length(self):
        long_line = "x" * (viewdata.OCR_LINE_MAX + 50)
        lines = [long_line] + [f"l{i}" for i in range(viewdata.OCR_LINES_MAX + 3)]
        out, truncated = viewdata._truncate_ocr(lines)
        self.assertEqual(len(out), viewdata.OCR_LINES_MAX)
        self.assertEqual(len(out[0]), viewdata.OCR_LINE_MAX)
        self.assertTrue(truncated)

    def test_truncate_ocr_within_limits_and_empty(self):
        self.assertEqual(viewdata._truncate_ocr(["a", 2]), (["a", "2"], False))
        self.assertEqual(viewdata._truncate_ocr(None), ([], False))
        self.assertEqual(viewdata._truncate_ocr([]), ([], False))
        exact = ["x"] * viewdata.OCR_LINES_MAX
        self.assertFalse(viewdata._truncate_ocr(exact)[1], "exactly at the cap is not truncated")

    def test_work2_lines_and_text(self):
        self.assertEqual(viewdata._work2_lines({"output": {"text": ["a", "b"]}}), 2)
        self.assertEqual(viewdata._work2_lines({"output": {"text": "a\n\n b \n"}}), 2)
        self.assertEqual(viewdata._work2_lines({"output": {"text": 5}}), 0)
        self.assertEqual(viewdata._work2_lines({}), 0)
        self.assertEqual(viewdata._work2_lines(None), 0)
        self.assertEqual(viewdata._work2_ocr_text({"output": {"text": ["a", 2]}}), ["a", "2"])
        self.assertEqual(viewdata._work2_ocr_text({"output": {"text": "a\n\nb"}}), ["a", "b"])
        self.assertEqual(viewdata._work2_ocr_text({"output": {"text": 5}}), [])
        self.assertEqual(viewdata._work2_ocr_text(None), [])

    def test_display_status_and_task_duration(self):
        self.assertEqual(viewdata._display_status({"status": "finished"}), "ok")
        self.assertEqual(viewdata._display_status({"status": "error"}), "fail")
        self.assertEqual(viewdata._display_status({"status": "running"}), "pending")
        self.assertEqual(viewdata._display_status({}), "none")
        task = {"worker_started_at": _iso(1, 1), "worker_finished_at": _iso(1, 2)}
        self.assertEqual(viewdata._task_duration_seconds(task), 3600.0)
        reversed_task = {"worker_started_at": _iso(1, 2), "worker_finished_at": _iso(1, 1)}
        self.assertIsNone(viewdata._task_duration_seconds(reversed_task))
        self.assertIsNone(viewdata._task_duration_seconds({"worker_started_at": _iso(1)}))
        self.assertIsNone(viewdata._task_duration_seconds({}))

    def test_timeline_histogram_empty_single_and_spread(self):
        self.assertEqual(viewdata._timeline_histogram([]), (None, None, []))
        self.assertEqual(
            viewdata._timeline_histogram([math.nan, math.inf]), (None, None, []), "non-finite"
        )
        lo, hi, buckets = viewdata._timeline_histogram([5.0, 5.0])
        self.assertEqual((lo, hi), (5.0, 5.0))
        self.assertEqual(buckets, [{"start": 5.0, "end": 5.0, "count": 2}])
        lo, hi, buckets = viewdata._timeline_histogram([0.0, 10.0, 5.0, 10.0])
        self.assertEqual((lo, hi), (0.0, 10.0))
        self.assertEqual(len(buckets), 48, "bucket count is stable")
        self.assertEqual(sum(b["count"] for b in buckets), 4)
        self.assertEqual(buckets[0]["count"], 1)
        self.assertEqual(buckets[-1]["count"], 2, "the max value lands in the last bucket")
        self.assertEqual(len(viewdata._timeline_histogram([0, 1], bucket_count=4)[2]), 4)


class TestRedactionAndJsonSafe(_EnvTestCase):
    def test_json_safe_coerces_paths_recursively(self):
        p = Path("/tmp/x")
        out = frontend._json_safe({"a": p, "b": [p, {"c": p}], "d": 1, "e": None})
        self.assertEqual(out, {"a": "/tmp/x", "b": ["/tmp/x", {"c": "/tmp/x"}], "d": 1, "e": None})
        json.dumps(out)  # must now be serialisable

    def test_redact_config_masks_secrets_and_summarises_tag_list(self):
        out = frontend._redact_config()
        self.assertEqual(out["OLLAMA_API_KEY"], "***")
        self.assertEqual(out["auth_token"], "***")
        self.assertEqual(out["client_secret"], "***")
        self.assertEqual(out["TAG_LIST"], "<4 tags>")
        self.assertEqual(out["vision_model"], "llava")
        self.assertEqual(out["source_dir"], str(self.env.src))
        # Only top-level keys are inspected for secrets; nested values are path-coerced.
        self.assertEqual(out["nested"], {"path": str(self.env.tmp), "list": [str(self.env.src), 1]})
        json.dumps(out)
        self.assertNotIn("sekrit", json.dumps(out))

    def test_redact_config_empty_tag_list_and_no_config(self):
        self.env.env_config["TAG_LIST"] = ""
        self.assertEqual(frontend._redact_config()["TAG_LIST"], "<0 tags>")
        self.data.env_config = None
        self.assertEqual(frontend._redact_config(), {})


class TestBackupAndPrune(unittest.TestCase):
    def test_keeps_only_five_newest_backups(self):
        with TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"v": 1}', encoding="utf-8")
            # Seed 7 older backups with strictly increasing mtimes.
            for i in range(7):
                bak = Path(tmp) / f"config.json.2020010{i}T000000Z.bak"
                bak.write_text(str(i), encoding="utf-8")
                os.utime(bak, (1_000_000 + i, 1_000_000 + i))
            frontend._backup_and_prune(cfg)
            baks = sorted(Path(tmp).glob("config.json.*.bak"), key=lambda p: p.stat().st_mtime)
            self.assertEqual(len(baks), 5)
            # The oldest seeded backups are gone; the new one (current mtime) survives.
            names = {b.name for b in baks}
            self.assertNotIn("config.json.20200100T000000Z.bak", names)
            self.assertNotIn("config.json.20200101T000000Z.bak", names)
            self.assertNotIn("config.json.20200102T000000Z.bak", names)
            self.assertTrue(any(b.read_text(encoding="utf-8") == '{"v": 1}' for b in baks))
            self.assertEqual(cfg.read_text(encoding="utf-8"), '{"v": 1}', "original untouched")

    def test_missing_config_is_a_noop(self):
        with TemporaryDirectory() as tmp:
            frontend._backup_and_prune(Path(tmp) / "nope.json")
            self.assertEqual(list(Path(tmp).iterdir()), [])


class TestLoaders(_EnvTestCase):
    def test_absent_artifacts_yield_empty_results(self):
        with TemporaryDirectory() as empty:
            empty = Path(empty)
            data = viewdata.ViewData(
                env_name="e",
                env_config={
                    "env_dir": empty,
                    "works": [
                        {"name": "work1", "output": "jsonl", "result_file": "w1.jsonl"},
                        {"name": "nofile", "output": "jsonl"},
                        {"name": "notjsonl", "output": "json", "result_file": "x.json"},
                    ],
                },
            )
            data.tracker_path = str(empty / "_tracker.json")
            data.annot_path = str(empty / "a.jsonl")
            data.wiki_path = str(empty / "w.ndjson")
            data.tags_path = str(empty / "t.json")
            data.thumb_dir = str(empty / "thumbs")
            self.assertEqual(data.load_tracker(), ({}, {}, {}))
            self.assertEqual(data.load_work_results(), {"work1": {}})
            self.assertEqual(data.load_telemetry(), [])
            self.assertEqual(data.load_logs(), [])
            self.assertEqual(data.load_annotations(), {})
            self.assertEqual(data.load_wiki(), {})
            self.assertEqual(data.load_tags_index(), EMPTY_TAGS)
            self.assertIsNone(data.load_record("a.png"))
            self.assertIsNone(data.find_original("a.png"))
            self.assertIsNone(data._thumb_path_for("a.png"))
            self.assertEqual(data.build_timeline()["rows"], [])

    def test_uninitialised_viewdata_degrades_without_raising(self):
        data = viewdata.ViewData()
        self.assertEqual(data.load_work_results(), {})
        self.assertEqual(data.list_per_source_works(), [])

    def test_load_tracker_splits_registry(self):
        sources, tasks, runs = self.data.load_tracker()
        self.assertEqual(len(sources), 4)
        self.assertEqual(len(tasks), 4)
        self.assertEqual(runs, {})

    def test_load_work_results_latest_valid_line_per_source(self):
        results = self.data.load_work_results()
        self.assertEqual(set(results), {"work1", "work2"})  # work3 has no result_file, work4 too
        self.assertEqual(
            results["work1"][self.env.keys["a.png"]]["output"]["answer"], "A cat on a sofa"
        )
        self.assertEqual(len(results["work1"]), 1, "junk / key-less lines are skipped")

    def test_load_work_results_last_record_wins(self):
        key = self.env.keys["a.png"]
        _write_jsonl(
            self.env.tmp / "work1.jsonl",
            [
                {"source_key": key, "output": {"answer": "old"}},
                {"source_key": key, "output": {"answer": "new"}},
            ],
        )
        self.assertEqual(self.data.load_work_results()["work1"][key]["output"]["answer"], "new")

    def test_load_telemetry_default_work_uses_latency(self):
        rows = self.data.load_telemetry()
        self.assertEqual(len(rows), 1, "only finished work1 tasks with a duration and a source")
        row = rows[0]
        self.assertEqual(row["filename"], "a.png")
        self.assertEqual(row["vision_latency_s"], 5.0)
        self.assertEqual((row["chart_value"], row["chart_unit"]), (5.0, "s"))
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["work_name"], "work1")

    def test_load_telemetry_work2_uses_registry_metric(self):
        rows = self.data.load_telemetry("work2")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["chart_value"], rows[0]["chart_unit"]), (2, "lines"))
        self.assertEqual(rows[0]["vision_latency_s"], 2.0)

    def test_load_telemetry_unknown_work_is_empty(self):
        self.assertEqual(self.data.load_telemetry("nope"), [])

    def test_load_telemetry_sorted_oldest_first_and_skips_orphans(self):
        sources, tasks, _ = self.data.load_tracker()
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        payload["tasks"]["t-late"] = {
            "source_key": self.env.keys["c.png"],
            "work_name": "work1",
            "status": "finished",
            "worker_started_at": _iso(5, 1),
            "worker_finished_at": _iso(5, 2),
        }
        payload["tasks"]["t-early"] = {
            "source_key": self.env.keys["b.png"],
            "work_name": "work1",
            "status": "finished",
            "worker_started_at": _iso(1, 1),
            "worker_finished_at": _iso(1, 2),
        }
        payload["tasks"]["t-orphan"] = {
            "source_key": "/no/such/source",
            "work_name": "work1",
            "status": "finished",
            "worker_started_at": _iso(6, 1),
            "worker_finished_at": _iso(6, 2),
        }
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        names = [r["filename"] for r in self.data.load_telemetry()]
        self.assertEqual(names, ["b.png", "a.png", "c.png"])

    def test_load_logs_lists_error_tasks(self):
        self.assertEqual(
            self.data.load_logs(),
            [
                {
                    "filename": "b.png",
                    "work_name": "work1",
                    "last_error": "boom",
                    "last_error_at": _iso(2, 9),
                }
            ],
        )

    def test_load_logs_newest_first(self):
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        payload["tasks"]["t-b2"] = {
            "source_key": self.env.keys["c.png"],
            "work_name": "work2",
            "status": "error",
            "last_error": "later",
            "last_error_at": _iso(9),
        }
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual([r["last_error"] for r in self.data.load_logs()], ["later", "boom"])

    def test_load_annotations_parses_and_strips_embedding(self):
        ann = self.data.load_annotations()
        self.assertEqual(set(ann), {"a.png", "b.png", "unknown"})
        self.assertEqual(ann["b.png"]["caption"], "legacy dog")
        self.assertNotIn("embedding_vector", ann["b.png"])
        self.assertEqual(ann["unknown"]["caption"], "nameless")

    def test_load_wiki_parses_and_names_anonymous_records(self):
        wiki = self.data.load_wiki()
        self.assertEqual(set(wiki), {"a.png", "unknown-7"})
        self.assertEqual(wiki["a.png"]["sid"], 1)

    def test_load_tags_index_parses(self):
        idx = self.data.load_tags_index()
        self.assertEqual(idx["total_screenshots"], 3)
        self.assertEqual(idx["top_tags"], [["pet", 2]])

    def test_list_per_source_works_only_enabled_per_source(self):
        self.assertEqual(self.data.list_per_source_works(), ["work1", "work2"])

    def test_thumb_path_for_stem_mapping(self):
        self.assertEqual(
            self.data._thumb_path_for("a.png"), os.path.abspath(self.env.thumbs / "a.jpg")
        )
        self.assertEqual(
            self.data._thumb_path_for("sub/dir/a.webp"), os.path.abspath(self.env.thumbs / "a.jpg")
        )
        self.assertIsNone(self.data._thumb_path_for("b.png"), "no thumbnail generated")

    def test_find_original_by_source_key_filename_and_annotation(self):
        a = self.env.keys["a.png"]
        self.assertEqual(self.data.find_original("a.png", a), a)
        self.assertEqual(self.data.find_original("a.png"), a, "filename lookup via the tracker")
        self.assertEqual(self.data.find_original("a.png", "/not/a/source"), a, "bad key ignored")
        self.assertIsNone(self.data.find_original(""))
        self.assertIsNone(self.data.find_original("unknown.png"))
        self.assertIsNone(self.data.find_original("gone.png"), "tracked but the file is gone")

    def test_find_original_falls_back_to_annotation_filepath(self):
        elsewhere = self.env.tmp / "elsewhere.png"
        elsewhere.write_bytes(b"x")
        _write_jsonl(
            self.env.tmp / "_annotations.jsonl",
            [{"filename": "legacy.png", "filepath": str(elsewhere)}],
        )
        self.assertEqual(self.data.find_original("legacy.png"), str(elsewhere))
        _write_jsonl(
            self.env.tmp / "_annotations.jsonl",
            [{"filename": "legacy.png", "filepath": str(self.env.tmp / "missing.png")}],
        )
        self.assertIsNone(self.data.find_original("legacy.png"))


class TestBuildOverview(_EnvTestCase):
    def test_counts_and_eta(self):
        ov = self.data.build_overview()
        self.assertEqual(ov["environment"], "test-env")
        self.assertEqual(ov["total"], 3, "the missing source is excluded")
        self.assertEqual(ov["processed"], 1)
        self.assertEqual(ov["remaining"], 2)
        self.assertEqual(ov["avg_latency_s"], 5.0)
        self.assertEqual(ov["speed_window"], 1)
        self.assertTrue(ov["has_speed"])
        self.assertEqual(ov["eta_seconds"], 10)
        self.assertEqual(ov["eta_human"], "0m")
        self.assertTrue(ov["projected_finish_iso"])
        self.assertNotIn("empty_result_rate", ov, "work1 has no registry extras")

    def test_no_speed_means_no_projection(self):
        ov = self.data.build_overview("nope")
        self.assertEqual((ov["processed"], ov["remaining"]), (0, 3))
        self.assertFalse(ov["has_speed"])
        self.assertEqual(ov["eta_seconds"], 0)
        self.assertEqual(ov["projected_finish_iso"], "")

    def test_all_done_has_zero_eta(self):
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        for key in ("b.png", "c.png"):
            payload["tasks"]["x-" + key] = {
                "source_key": self.env.keys[key],
                "work_name": "work1",
                "status": "finished",
                "worker_started_at": _iso(1, 1),
                "worker_finished_at": _iso(1, 2),
            }
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        ov = self.data.build_overview()
        self.assertEqual(ov["remaining"], 0)
        self.assertEqual(ov["eta_human"], "0m")
        self.assertEqual(ov["projected_finish_iso"], "")

    def test_work2_overview_extras(self):
        ov = self.data.build_overview("work2")
        self.assertEqual(ov["empty_result_rate"], 0.0, "the one finished work2 has 2 lines")
        self.assertEqual(ov["error_rate"], 0.0)

    def test_work2_empty_and_error_rates(self):
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        payload["tasks"]["w2-b"] = {
            "source_key": self.env.keys["b.png"],
            "work_name": "work2",
            "status": "finished",
            "worker_started_at": _iso(1, 1),
            "worker_finished_at": _iso(1, 2),
        }  # finished but no OCR result -> empty
        payload["tasks"]["w2-c"] = {
            "source_key": self.env.keys["c.png"],
            "work_name": "work2",
            "status": "error",
        }
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        ov = self.data.build_overview("work2")
        self.assertEqual(ov["empty_result_rate"], 0.5)
        self.assertEqual(ov["error_rate"], round(1 / 3, 3))

    def test_work2_rates_none_without_attempts(self):
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        payload["tasks"] = {}
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        ov = self.data.build_overview("work2")
        self.assertIsNone(ov["empty_result_rate"])
        self.assertIsNone(ov["error_rate"])


class TestBuildTimelineAndRecord(_EnvTestCase):
    def test_rows_newest_first_and_merged_fields(self):
        tl = self.data.build_timeline()
        names = [r["filename"] for r in tl["rows"]]
        self.assertEqual(names, ["c.png", "b.png", "a.png"], "missing source excluded")
        self.assertEqual((tl["shown"], tl["shown_total"], tl["total_rows"]), (3, 3, 3))
        self.assertFalse(tl["has_more"])
        by = {r["filename"]: r for r in tl["rows"]}
        a, b, c = by["a.png"], by["b.png"], by["c.png"]
        self.assertEqual(a["answer"], "A cat on a sofa")
        self.assertEqual(a["caption"], a["answer"])
        self.assertEqual(a["status"], "ok")
        self.assertEqual(a["telem_latency_s"], 5.0)
        self.assertEqual(a["ocr_text"], ["line one", "line two"], "work2 result wins")
        self.assertTrue(a["in_wiki"])
        self.assertTrue(a["has_thumb"])
        self.assertEqual(a["original_path"], self.env.keys["a.png"])
        self.assertEqual(a["mtime_epoch"], _epoch(1))
        self.assertEqual(b["answer"], "legacy dog", "falls back to the annotation caption")
        self.assertEqual(b["status"], "fail")
        self.assertEqual(b["tags"], ["dog", "pet"])
        self.assertEqual(b["ocr_text"], ["legacy ocr"])
        self.assertEqual(b["quality"], 0.75)
        self.assertEqual(b["entities"], ["Rex"])
        self.assertFalse(b["in_wiki"])
        self.assertFalse(b["has_thumb"])
        self.assertEqual(c["status"], "pending")
        self.assertEqual(c["answer"], "")
        self.assertIsNone(c["telem_latency_s"])
        self.assertEqual(tl["mtime_min_epoch"], _epoch(1))
        self.assertEqual(tl["mtime_max_epoch"], _epoch(3))
        self.assertEqual(len(tl["mtime_buckets"]), 48)

    def test_pagination(self):
        page1 = self.data.build_timeline(limit=2)
        self.assertEqual([r["filename"] for r in page1["rows"]], ["c.png", "b.png"])
        self.assertTrue(page1["has_more"])
        page2 = self.data.build_timeline(limit=2, offset=2)
        self.assertEqual([r["filename"] for r in page2["rows"]], ["a.png"])
        self.assertFalse(page2["has_more"])
        self.assertEqual(page2["shown_total"], 3)

    def test_tag_and_query_filters(self):
        tl = self.data.build_timeline(tag_filter="pet")
        self.assertEqual({r["filename"] for r in tl["rows"]}, {"a.png", "b.png"})
        tl = self.data.build_timeline(tag_filter="dog")
        self.assertEqual([r["filename"] for r in tl["rows"]], ["b.png"])
        self.assertEqual(tl["total_rows"], 3, "total_rows is pre-filter")
        tl = self.data.build_timeline(query="SOFA")
        self.assertEqual([r["filename"] for r in tl["rows"]], ["a.png"])
        self.assertEqual(self.data.build_timeline(query="zzz")["rows"], [])

    def test_mtime_range_filter(self):
        tl = self.data.build_timeline(mtime_from=_epoch(2), mtime_to=_epoch(3))
        self.assertEqual([r["filename"] for r in tl["rows"]], ["c.png", "b.png"])
        # Only a complete range filters at this layer.
        self.assertEqual(len(self.data.build_timeline(mtime_from=_epoch(3))["rows"]), 3)

    def test_window_limit_caps_rows_and_unknown_window_falls_back(self):
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        for i in range(60):
            key = f"/virtual/{i}.png"
            payload["sources"][key] = {
                "filename": f"v{i}.png",
                "modified_at": datetime(2023, 1, 1, tzinfo=timezone.utc).isoformat(),
            }
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(self.data.build_timeline()["total_rows"], 50)
        self.assertEqual(self.data.build_timeline(window_limit=100)["total_rows"], 63)
        self.assertEqual(
            self.data.build_timeline(window_limit=7)["total_rows"], 50, "unsupported -> default"
        )
        # The newest rows survive the window cut.
        names = [r["filename"] for r in self.data.build_timeline()["rows"][:3]]
        self.assertEqual(names, ["c.png", "b.png", "a.png"])

    def test_unparseable_mtime_sorts_last_and_stays_out_of_domain(self):
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        payload["sources"]["/virtual/odd.png"] = {"filename": "odd.png", "modified_at": "garbage"}
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        tl = self.data.build_timeline()
        self.assertEqual(tl["rows"][-1]["filename"], "odd.png")
        self.assertEqual(tl["rows"][-1]["mtime_epoch"], 0.0)
        self.assertEqual(tl["mtime_min_epoch"], _epoch(1))

    def test_load_record_by_filename_and_source_key(self):
        rec = self.data.load_record("a.png")
        self.assertEqual(rec["source_key"], self.env.keys["a.png"])
        self.assertEqual(rec["filename"], "a.png")
        self.assertEqual(rec["answer"], "A cat on a sofa")
        self.assertEqual(rec["ocr_text"], ["line one", "line two"])
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["telem_status"], "finished")
        self.assertEqual(rec["telem_latency_s"], 5.0)
        self.assertFalse(rec["ocr_truncated"])
        self.assertEqual(rec["mtime_iso"], _iso(1))
        by_key = self.data.load_record("wrong-name.png", self.env.keys["a.png"])
        self.assertEqual(by_key["filename"], "a.png", "an exact source_key wins over the name")

    def test_load_record_legacy_annotation_fallback(self):
        rec = self.data.load_record("b.png")
        self.assertEqual(rec["answer"], "legacy dog")
        self.assertEqual(rec["tags"], ["dog", "pet"])
        self.assertEqual(rec["entities"], ["Rex"])
        self.assertEqual(rec["quality_score"], 0.75)
        self.assertEqual(rec["ocr_text"], ["legacy ocr"])
        self.assertEqual(rec["status"], "fail")

    def test_load_record_full_ocr_not_truncated(self):
        many = [f"line {i}" for i in range(viewdata.OCR_LINES_MAX + 5)]
        _write_jsonl(
            self.env.tmp / "work2.jsonl",
            [{"source_key": self.env.keys["a.png"], "output": {"text": many}}],
        )
        self.assertEqual(self.data.load_record("a.png")["ocr_text"], many)

    def test_load_record_missing_returns_none(self):
        self.assertIsNone(self.data.load_record("nope.png"))
        self.assertIsNone(self.data.load_record("nope.png", "/not/a/source"))
        self.assertIsNone(self.data.load_record("gone.png"), "a missing source is not served")
        self.assertIsNone(self.data.load_record("gone.png", self.env.keys["gone.png"]))


class _ServerTestCase(_EnvTestCase):
    """Adds a real ThreadingHTTPServer on an ephemeral port, tokenless."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.server = frontend.ThreadingHTTPServer(("127.0.0.1", 0), frontend.Handler)
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()

        def _stop():
            self.server.shutdown()
            self.server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)

    def fetch(self, path):
        """(status, headers, raw body bytes); HTTP errors are returned, not raised."""
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        try:
            with urllib.request.urlopen(url) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.headers, err.read()

    def get_json(self, path):
        status, _, body = self.fetch(path)
        return status, json.loads(body)

    def raw_get(self, request_target):
        """GET with the request target sent verbatim (urllib would normalise ``..``)."""
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            conn.request("GET", request_target)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()


class TestSimpleApiRoutes(_ServerTestCase):
    def test_overview_route_and_work_param(self):
        status, body = self.get_json("/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual((body["total"], body["processed"]), (3, 1))
        status, body = self.get_json("/api/overview?work=work2")
        self.assertEqual(status, 200)
        self.assertIn("empty_result_rate", body)

    def test_works_route(self):
        self.assertEqual(self.get_json("/api/works"), (200, ["work1", "work2"]))

    def test_config_route_is_redacted(self):
        status, body = self.get_json("/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(body["environment"], "test-env")
        self.assertEqual(body["config"]["OLLAMA_API_KEY"], "***")
        self.assertEqual(body["config"]["TAG_LIST"], "<4 tags>")
        self.assertNotIn("sekrit", json.dumps(body))

    def test_tags_route_present_and_absent(self):
        self.assertEqual(self.get_json("/api/tags")[1]["total_screenshots"], 3)
        (self.env.tmp / "tags_index.json").unlink()
        self.assertEqual(self.get_json("/api/tags"), (200, EMPTY_TAGS))

    def test_logs_route(self):
        status, body = self.get_json("/api/logs")
        self.assertEqual(status, 200)
        self.assertEqual([r["filename"] for r in body], ["b.png"])

    def test_telemetry_route(self):
        status, body = self.get_json("/api/telemetry")
        self.assertEqual((status, [r["filename"] for r in body]), (200, ["a.png"]))
        status, body = self.get_json("/api/telemetry?work=work2")
        self.assertEqual(body[0]["chart_unit"], "lines")

    def test_unknown_route_404(self):
        status, body = self.get_json("/api/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(body, {"error": "unknown route"})

    def test_empty_environment_serves_empty_payloads_not_500(self):
        for name in ("_tracker.json", "_annotations.jsonl", "wiki.ndjson", "tags_index.json"):
            p = self.env.tmp / name
            if p.exists():
                p.unlink()
        for route, expected in (
            ("/api/logs", []),
            ("/api/telemetry", []),
            ("/api/tags", EMPTY_TAGS),
        ):
            self.assertEqual(self.get_json(route), (200, expected), route)
        status, body = self.get_json("/api/timeline")
        self.assertEqual(status, 200)
        self.assertEqual(body["rows"], [])
        self.assertEqual(body["mtime_buckets"], [])
        self.assertIsNone(body["mtime_min_epoch"])


class TestRecordRoute(_ServerTestCase):
    def test_missing_filename_is_400(self):
        for route in ("/api/record", "/api/record?filename=", "/api/record?source_key=x"):
            status, body = self.get_json(route)
            self.assertEqual(status, 400, route)
            self.assertEqual(body, {"error": "filename required"})

    def test_unknown_record_is_404(self):
        status, body = self.get_json("/api/record?filename=nope.png")
        self.assertEqual((status, body), (404, {"error": "not found"}))

    def test_missing_source_is_404(self):
        self.assertEqual(self.get_json("/api/record?filename=gone.png")[0], 404)

    def test_known_record_is_200(self):
        status, body = self.get_json("/api/record?filename=a.png")
        self.assertEqual(status, 200)
        self.assertEqual(body["filename"], "a.png")
        self.assertEqual(body["answer"], "A cat on a sofa")
        self.assertEqual(body["ocr_text"], ["line one", "line two"])

    def test_source_key_param_is_url_decoded(self):
        key = urllib.parse.quote(self.env.keys["b.png"], safe="")
        status, body = self.get_json(f"/api/record?filename=ignored.png&source_key={key}")
        self.assertEqual(status, 200)
        self.assertEqual(body["filename"], "b.png")

    def test_unicode_filename(self):
        key = str(self.env.src / "caf\u00e9 \u2615.png")
        Path(key).write_bytes(b"x")
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        payload["sources"][key] = {"filename": "caf\u00e9 \u2615.png", "modified_at": _iso(5)}
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        name = urllib.parse.quote("caf\u00e9 \u2615.png")
        status, body = self.get_json(f"/api/record?filename={name}")
        self.assertEqual(status, 200)
        self.assertEqual(body["filename"], "caf\u00e9 \u2615.png")


class TestTimelineRoute(_ServerTestCase):
    def names(self, query=""):
        status, body = self.get_json("/api/timeline" + query)
        self.assertEqual(status, 200, query)
        return [r["filename"] for r in body["rows"]]

    def test_defaults(self):
        status, body = self.get_json("/api/timeline")
        self.assertEqual(status, 200)
        self.assertEqual([r["filename"] for r in body["rows"]], ["c.png", "b.png", "a.png"])
        self.assertEqual(body["total_rows"], 3)

    def test_limit_and_offset(self):
        self.assertEqual(self.names("?limit=1"), ["c.png"])
        self.assertEqual(self.names("?limit=1&offset=1"), ["b.png"])
        status, body = self.get_json("/api/timeline?limit=1")
        self.assertTrue(body["has_more"])

    def test_junk_limit_and_offset_fall_back(self):
        self.assertEqual(self.names("?limit=abc"), ["c.png", "b.png", "a.png"], "no limit")
        self.assertEqual(self.names("?limit=1.5"), ["c.png", "b.png", "a.png"])
        self.assertEqual(self.names("?offset=xyz"), ["c.png", "b.png", "a.png"], "offset 0")
        self.assertEqual(self.names("?limit=2&offset=zz"), ["c.png", "b.png"])
        self.assertEqual(self.names("?limit=&offset="), ["c.png", "b.png", "a.png"])

    def test_junk_window_falls_back_to_default(self):
        payload = json.loads(self.env.tracker_path.read_text(encoding="utf-8"))
        for i in range(60):
            payload["sources"][f"/virtual/{i}.png"] = {
                "filename": f"v{i}.png",
                "modified_at": datetime(2023, 1, 1, tzinfo=timezone.utc).isoformat(),
            }
        self.env.tracker_path.write_text(json.dumps(payload), encoding="utf-8")
        total = lambda q: self.get_json("/api/timeline" + q)[1]["total_rows"]  # noqa: E731
        self.assertEqual(total(""), 50)
        self.assertEqual(total("?window=abc"), 50)
        self.assertEqual(total("?window=7"), 50, "not one of TIMELINE_WINDOWS")
        self.assertEqual(total("?window=-1"), 50)
        self.assertEqual(total("?window=100"), 63)

    def test_mtime_range_filters(self):
        lo, hi = _epoch(2), _epoch(3)
        self.assertEqual(self.names(f"?mtime_from={lo}&mtime_to={hi}"), ["c.png", "b.png"])

    def test_reversed_mtime_range_is_swapped(self):
        lo, hi = _epoch(2), _epoch(3)
        forward = self.names(f"?mtime_from={lo}&mtime_to={hi}")
        self.assertEqual(self.names(f"?mtime_from={hi}&mtime_to={lo}"), forward)
        self.assertEqual(forward, ["c.png", "b.png"])

    def test_lone_mtime_bound_is_dropped(self):
        everything = ["c.png", "b.png", "a.png"]
        self.assertEqual(self.names(f"?mtime_from={_epoch(3)}"), everything)
        self.assertEqual(self.names(f"?mtime_to={_epoch(1)}"), everything)

    def test_junk_mtime_bounds_are_ignored(self):
        everything = ["c.png", "b.png", "a.png"]
        self.assertEqual(self.names("?mtime_from=abc&mtime_to=def"), everything)
        self.assertEqual(self.names("?mtime_from=nan&mtime_to=inf"), everything)
        self.assertEqual(self.names(f"?mtime_from=abc&mtime_to={_epoch(1)}"), everything)

    def test_tag_and_text_query(self):
        self.assertEqual(self.names("?tag=dog"), ["b.png"])
        self.assertEqual(self.names("?tag=nonexistent"), [])
        self.assertEqual(self.names("?q=sofa"), ["a.png"])
        self.assertEqual(self.names("?status=ok"), ["c.png", "b.png", "a.png"], "status ignored")


class TestThumbRoute(_ServerTestCase):
    def test_serves_generated_thumbnail(self):
        status, headers, body = self.fetch("/thumb/a.png")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertEqual(body, b"JPEG-a")
        self.assertEqual(self.fetch("/thumb/a.jpg")[2], b"JPEG-a", "stem mapping, any extension")

    def test_missing_thumbnail_is_404(self):
        status, _, body = self.fetch("/thumb/b.png")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "thumb not generated"})
        self.assertEqual(self.fetch("/thumb/")[0], 404)

    def test_path_traversal_cannot_escape_thumb_dir(self):
        secret = self.env.tmp / "secret.jpg"
        self.assertTrue(secret.is_file(), "fixture: the sibling file exists and is readable")
        attempts = (
            "/thumb/../secret.jpg",
            "/thumb/..%2Fsecret.jpg",
            "/thumb/%2e%2e/secret.jpg",
            "/thumb/%2e%2e%2fsecret.jpg",
            "/thumb/..%5Csecret.jpg",
            "/thumb/....//secret.jpg",
            "/thumb/" + urllib.parse.quote(str(secret), safe=""),
            "/thumb//" + str(secret).lstrip("/"),
            "/thumb/..",
            "/thumb/%2e%2e",
            "/thumb/.",
        )
        for target in attempts:
            status, body = self.raw_get(target)
            self.assertNotEqual(body, b"TOP-SECRET", target)
            self.assertNotEqual(status, 200, target)

    def test_traversal_with_original_flag_does_not_leak_files(self):
        secret = self.env.tmp / "secret.jpg"
        status, body = self.raw_get(
            "/thumb/" + urllib.parse.quote(str(secret), safe="") + "?original=1"
        )
        self.assertEqual(status, 404, "an untracked absolute path is not an original")
        self.assertNotEqual(body, b"TOP-SECRET")
        status, body = self.raw_get("/thumb/..%2Fsecret.jpg?original=1")
        self.assertEqual(status, 404)

    def test_original_serves_source_file(self):
        status, headers, body = self.fetch("/thumb/a.png?original=1")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"\x89PNG-a.png")
        self.assertEqual(headers["Content-Type"], "image/png")

    def test_original_by_source_key(self):
        key = urllib.parse.quote(self.env.keys["b.png"], safe="")
        status, _, body = self.fetch(f"/thumb/whatever.png?original=1&source_key={key}")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"\x89PNG-b.png")

    def test_original_not_found_is_404(self):
        status, _, body = self.fetch("/thumb/unknown.png?original=1")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "original not found"})

    def test_original_param_other_than_1_serves_thumbnail(self):
        status, headers, body = self.fetch("/thumb/a.png?original=0")
        self.assertEqual((status, body), (200, b"JPEG-a"))
        self.assertEqual(headers["Content-Type"], "image/jpeg")


class TestDataRoutesAuthGate(_ServerTestCase):
    """The data routes stay behind the token when one is configured (regression guard)."""

    def test_data_routes_401_without_token_and_200_with(self):
        with mock.patch.dict(os.environ, {"WEBUI_TOKEN": "s3cret"}):
            for route in ("/api/record?filename=a.png", "/api/timeline", "/thumb/a.png"):
                self.assertEqual(self.fetch(route)[0], 401, route)
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.server.server_address[1]}/api/record?filename=a.png",
                headers={"Authorization": "Bearer s3cret"},
            )
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 200)


if __name__ == "__main__":
    unittest.main()

"""Behavioural coverage for the tracker ledger (issue #70).

``tracker.py`` is the pipeline's queue ledger / source of truth: it owns source
reconciliation, the per-source task lifecycle, and the atomic checkpointing that
makes runs resumable and idempotent. It is pure stdlib (no Ollama, no Pillow),
so it is fully unit-testable in the fast CI ``lint`` job -- but before this
suite it had zero behavioural coverage.

These tests exercise every public function plus the small helpers it leans on,
covering the happy path and at least one edge/error path for each group:

    * ``is_temp_artifact``        -- case-insensitive debris detection
    * ``save_tracker``/``load_registry`` -- atomic round-trip + legacy/corrupt no-raise
    * ``reconcile``/``list_source_paths`` -- new vs. refreshed, debris/dotfile skip
    * ``ensure_tasks``            -- re-ingest reset vs. untouched finished work
    * ``pending_tasks``           -- stale/recent/finished/missing-source rules
    * ``claim_task``/``fail_task``/``finish_task`` -- task lifecycle
    * ``tally``/``build_summary`` -- run counts + per-work breakdown
    * ``telemetry_from_tracker``  -- finished-with-timestamp rows, ascending

The suite is hermetic: real files live only under a throwaway temp dir, no
network or Ollama is touched, and deterministic ordering comes from explicit
``os.utime`` mtimes rather than wall-clock timing.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import tracker  # noqa: E402


def _mkfile(path, mtime=None, content=b"img"):
    """Create ``path`` with optional content, then pin its mtime via ``os.utime``."""
    with open(path, "wb") as fh:
        fh.write(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class _TempDirCase(unittest.TestCase):
    """A throwaway source directory, torn down after each test."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="tracker-test-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)


# ---------------------------------------------------------------------------
# is_temp_artifact
# ---------------------------------------------------------------------------


class TestIsTempArtifact(unittest.TestCase):
    def test_known_markers_match_case_insensitively(self):
        for name in ("photo.tmpresize.jpg", "IMG.PART", "download.icloud", "a.tmp.b.jpg"):
            self.assertTrue(tracker.is_temp_artifact(name), name)

    def test_normal_filenames_are_not_debris(self):
        for name in ("photo.jpg", "IMG_1234.JPG", "readme.txt", "notes.md"):
            self.assertFalse(tracker.is_temp_artifact(name), name)

    def test_part_marker_requires_a_leading_dot(self):
        # ".part" must match the debris suffix, not the substring "part".
        self.assertFalse(tracker.is_temp_artifact("partial.jpg"))
        self.assertTrue(tracker.is_temp_artifact("photo.part"))


# ---------------------------------------------------------------------------
# Small helpers: file_key / _iso_from_timestamp / _now_iso / task_id / new_task
# ---------------------------------------------------------------------------


class TestHelpers(unittest.TestCase):
    def test_file_key_is_abspath_and_normalises_relatives(self):
        self.assertEqual(tracker.file_key("/abs/pic.jpg"), "/abs/pic.jpg")
        self.assertEqual(tracker.file_key("rel.jpg"), os.path.abspath("rel.jpg"))

    def test_iso_from_timestamp_is_roundtrip_parseable(self):
        self.assertEqual(tracker._iso_from_timestamp(0), "1970-01-01T00:00:00+00:00")
        dt = datetime.fromisoformat(tracker._iso_from_timestamp(1700000000))
        self.assertEqual(dt, datetime.fromtimestamp(1700000000, tz=tracker.UTC))

    def test_now_iso_is_recent_and_tz_aware(self):
        dt = datetime.fromisoformat(tracker._now_iso())
        self.assertIsNotNone(dt.tzinfo)
        self.assertLess(abs((datetime.now(tz=tracker.UTC) - dt).total_seconds()), 5)

    def test_task_id_is_deterministic_and_content_sensitive(self):
        a = tracker.task_id("/src/a.jpg", "work1")
        self.assertEqual(a, tracker.task_id("/src/a.jpg", "work1"))
        self.assertNotEqual(a, tracker.task_id("/src/a.jpg", "work2"))
        self.assertNotEqual(a, tracker.task_id("/src/b.jpg", "work1"))
        self.assertRegex(a, r"^[0-9a-f]{64}$")
        # task_id routes through file_key, so a relative and its abspath collide.
        self.assertEqual(
            tracker.task_id("a.jpg", "w"),
            tracker.task_id(os.path.abspath("a.jpg"), "w"),
        )

    def test_new_task_shape_is_unclaimed_and_pending(self):
        task = tracker.new_task("/src/a.jpg", "work1", "M1")
        self.assertEqual(
            task,
            {
                "source_key": "/src/a.jpg",
                "work_name": "work1",
                "input_modified_at": "M1",
                "status": "pending",
                "worker_started_at": None,
                "worker_id": None,
                "worker_finished_at": None,
                "retry_count": 0,
            },
        )


class TestSourceMetadata(_TempDirCase):
    def test_real_file_reports_filename_mtime_and_discovered_at(self):
        path = _mkfile(os.path.join(self.d, "pic.jpg"), mtime=123456)
        meta = tracker.source_metadata(path, discovered_at="2026-01-01T00:00:00+00:00")
        self.assertEqual(meta["filename"], "pic.jpg")
        self.assertEqual(meta["modified_at"], tracker._iso_from_timestamp(123456))
        self.assertEqual(meta["discovered_at"], "2026-01-01T00:00:00+00:00")
        self.assertFalse(meta["missing"])

    def test_new_source_reuses_passed_metadata(self):
        meta = {"filename": "x.jpg", "modified_at": "M", "discovered_at": "D", "missing": False}
        self.assertEqual(tracker.new_source("/any/path", metadata=meta), dict(meta))

    def test_new_source_reads_metadata_when_not_supplied(self):
        path = _mkfile(os.path.join(self.d, "pic.jpg"), mtime=123456)
        rec = tracker.new_source(path, discovered_at="D")
        self.assertEqual(rec["filename"], "pic.jpg")
        self.assertEqual(rec["discovered_at"], "D")

    def test_birthtime_falls_back_to_ctime_when_absent(self):
        class _FakeStat:
            st_mtime = 111.0
            st_ctime = 222.0  # deliberately no st_birthtime

        with mock.patch.object(tracker.os, "stat", return_value=_FakeStat()):
            meta = tracker.source_metadata("/whatever/pic.jpg")
        # created_at used the ctime (birthtime absent), modified_at used the mtime.
        self.assertEqual(meta["created_at"], tracker._iso_from_timestamp(222.0))
        self.assertEqual(meta["modified_at"], tracker._iso_from_timestamp(111.0))


# ---------------------------------------------------------------------------
# load_registry / save_tracker (atomic + legacy/corrupt no-raise)
# ---------------------------------------------------------------------------


EMPTY = {"schema_version": tracker.SCHEMA_VERSION, "sources": {}, "tasks": {}, "runs": {}}


class TestLoadRegistry(unittest.TestCase):
    def test_missing_file_returns_empty_schema3_payload(self):
        self.assertEqual(
            tracker.load_registry("/no/such/file/registry.json"),
            EMPTY,
        )

    def test_corrupt_json_returns_empty_payload_without_raising(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{ not valid json")
            self.assertEqual(tracker.load_registry(path), EMPTY)

    def test_legacy_schema_returns_empty_payload(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": 2, "sources": {"k": 1}}, fh)
            self.assertEqual(tracker.load_registry(path), EMPTY)

    def test_schema3_but_sources_not_a_dict_returns_empty_payload(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": 3, "sources": ["not-a-dict"], "tasks": {}}, fh)
            self.assertEqual(tracker.load_registry(path), EMPTY)

    def test_schema3_with_non_dict_runs_defaults_runs_to_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": 3, "sources": {}, "tasks": {}, "runs": "oops"}, fh)
            self.assertEqual(tracker.load_registry(path)["runs"], {})

    def test_valid_schema3_round_trips_sources_tasks_runs(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            payload = {
                "schema_version": 3,
                "sources": {"k": {"modified_at": "M"}},
                "tasks": {"t": {"status": "finished"}},
                "runs": {"r1": {"x": 1}},
            }
            tracker.save_tracker(path, payload)
            loaded = tracker.load_registry(path)
            self.assertEqual(loaded["sources"], payload["sources"])
            self.assertEqual(loaded["tasks"], payload["tasks"])
            self.assertEqual(loaded["runs"], payload["runs"])
            self.assertEqual(loaded["schema_version"], 3)


class TestLoadRegistryWarning(unittest.TestCase):
    """Issue #146: a lost tracker must be distinguishable from no history yet."""

    def test_absent_file_stays_silent(self):
        with mock.patch.object(tracker.log, "warning") as warn:
            self.assertEqual(tracker.load_registry("/no/such/file/registry.json"), EMPTY)
        warn.assert_not_called()

    def test_corrupt_json_warns_with_path_and_reason(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{ not valid json")
            with self.assertLogs("tracker", level="WARNING") as ctx:
                self.assertEqual(tracker.load_registry(path), EMPTY)
        self.assertEqual(len(ctx.output), 1)
        self.assertIn(path, ctx.output[0])
        self.assertIn("could not be read", ctx.output[0])

    def test_legacy_schema_version_warns_with_path_and_version(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": 2, "sources": {"k": 1}}, fh)
            with self.assertLogs("tracker", level="WARNING") as ctx:
                self.assertEqual(tracker.load_registry(path), EMPTY)
        self.assertEqual(len(ctx.output), 1)
        self.assertIn(path, ctx.output[0])
        self.assertIn("unrecognized schema_version", ctx.output[0])

    def test_unreadable_file_warns(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{}")
            os.chmod(path, 0o000)
            try:
                with self.assertLogs("tracker", level="WARNING") as ctx:
                    self.assertEqual(tracker.load_registry(path), EMPTY)
            finally:
                os.chmod(path, 0o644)
        self.assertEqual(len(ctx.output), 1)
        self.assertIn(path, ctx.output[0])
        self.assertIn("could not be read", ctx.output[0])

    def test_valid_file_emits_no_warning(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            tracker.save_tracker(path, {"schema_version": 3, "sources": {"k": {}}, "tasks": {}})
            with mock.patch.object(tracker.log, "warning") as warn:
                loaded = tracker.load_registry(path)
            warn.assert_not_called()
        self.assertEqual(loaded["sources"], {"k": {}})


class TestSaveTracker(unittest.TestCase):
    def test_non_dict_payload_is_a_noop(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            for bad in ("a string", None, [1, 2, 3], 42):
                tracker.save_tracker(path, bad)
            self.assertFalse(os.path.exists(path), f"non-dict payload {bad!r} must not write")

    def test_atomic_write_leaves_no_stray_tmp_on_success(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "registry.json")
            tracker.save_tracker(path, {"sources": {"k": {}}, "tasks": {}})
            self.assertTrue(os.path.isfile(path))
            remaining = sorted(os.listdir(d))
            self.assertEqual(
                remaining,
                ["registry.json"],
                "the atomic write's .tmp intermediate must be replaced, not left behind",
            )
            # And what is on disk is the exact coerced payload, not a half-write.
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["sources"], {"k": {}})

    def test_accepts_a_pathlib_path(self):
        import pathlib

        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "registry.json"
            tracker.save_tracker(path, {"sources": {}, "tasks": {}})
            self.assertTrue(path.is_file())


# ---------------------------------------------------------------------------
# reconcile / list_source_paths
# ---------------------------------------------------------------------------


class TestReconcile(_TempDirCase):
    def _three_images(self):
        _mkfile(os.path.join(self.d, "a.jpg"), mtime=1000)
        _mkfile(os.path.join(self.d, "b.jpg"), mtime=3000)
        _mkfile(os.path.join(self.d, "c.jpg"), mtime=2000)

    def test_new_files_are_appended_with_counts(self):
        self._three_images()
        files = {}
        new_count, source_count = tracker.reconcile(self.d, {"jpg"}, files)
        self.assertEqual(new_count, 3)
        self.assertEqual(source_count, 3)
        rec = files[tracker.file_key(os.path.join(self.d, "a.jpg"))]
        self.assertEqual(rec["filename"], "a.jpg")
        self.assertFalse(rec["missing"])
        self.assertIn("discovered_at", rec)

    def test_existing_records_keep_identity_but_refresh_mtime(self):
        self._three_images()
        files = {}
        tracker.reconcile(self.d, {"jpg"}, files)
        key = tracker.file_key(os.path.join(self.d, "a.jpg"))
        discovered = files[key]["discovered_at"]
        old_modified = files[key]["modified_at"]

        # Touch a.jpg so its mtime changes; the record must survive and refresh.
        _mkfile(os.path.join(self.d, "a.jpg"), mtime=9000)
        new_count, source_count = tracker.reconcile(self.d, {"jpg"}, files)
        self.assertEqual(new_count, 0)
        self.assertEqual(source_count, 3)
        self.assertEqual(files[key]["discovered_at"], discovered, "identity must be preserved")
        self.assertNotEqual(files[key]["modified_at"], old_modified, "mtime must refresh")

    def test_debris_and_dotfiles_are_skipped(self):
        self._three_images()
        _mkfile(os.path.join(self.d, "a.jpg.tmpresize"), mtime=4000)
        _mkfile(os.path.join(self.d, "b.jpg.part"), mtime=4000)
        _mkfile(os.path.join(self.d, ".hidden.jpg"), mtime=4000)
        _mkfile(os.path.join(self.d, "notes.txt"), mtime=4000)
        files = {}
        new_count, source_count = tracker.reconcile(self.d, {"jpg"}, files)
        self.assertEqual(new_count, 3)
        self.assertEqual(source_count, 3)
        self.assertTrue(all(not tracker.is_temp_artifact(n) for n in files))

    def test_directory_accepts_a_list_of_dirs(self):
        other = tempfile.mkdtemp(prefix="tracker-test2-")
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        _mkfile(os.path.join(self.d, "a.jpg"), mtime=1000)
        _mkfile(os.path.join(other, "z.jpg"), mtime=1000)
        files = {}
        new_count, source_count = tracker.reconcile([self.d, other], {"jpg"}, files)
        self.assertEqual(new_count, 2)
        self.assertEqual(source_count, 2)

    def test_list_source_paths_orders_by_mtime_when_newest_first(self):
        self._three_images()
        newest = tracker.list_source_paths(self.d, {"jpg"}, newest_first=True)
        self.assertEqual(
            [os.path.basename(p) for p in newest],
            ["b.jpg", "c.jpg", "a.jpg"],  # mtime desc: 3000, 2000, 1000
        )

    def test_list_source_paths_default_order_is_lexical(self):
        self._three_images()
        ordered = tracker.list_source_paths(self.d, {"jpg"})
        self.assertEqual(
            [os.path.basename(p) for p in ordered],
            ["a.jpg", "b.jpg", "c.jpg"],
        )


# ---------------------------------------------------------------------------
# ensure_tasks
# ---------------------------------------------------------------------------


class TestEnsureTasks(unittest.TestCase):
    def test_creates_a_pending_task_per_source_and_work(self):
        sources = {"/src/a.jpg": {"modified_at": "M1"}}
        tasks = {}
        result = tracker.ensure_tasks(sources, tasks, ["work1", "work2"])
        self.assertIs(result, tasks)
        self.assertEqual(len(tasks), 2)
        key = tracker.task_id("/src/a.jpg", "work1")
        self.assertEqual(tasks[key]["status"], "pending")
        self.assertEqual(tasks[key]["input_modified_at"], "M1")

    def test_changed_source_modified_at_resets_to_pending(self):
        key = tracker.task_id("/src/a.jpg", "work1")
        finished = tracker.new_task("/src/a.jpg", "work1", "M1")
        finished.update(
            status="finished",
            worker_id="w1",
            worker_started_at="S",
            worker_finished_at="F",
            retry_count=3,
        )
        tasks = {key: finished}
        # Source modified_at advanced to M2 -> re-ingest path resets the task.
        tracker.ensure_tasks({"/src/a.jpg": {"modified_at": "M2"}}, tasks, ["work1"])
        task = tasks[key]
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["input_modified_at"], "M2")
        self.assertIsNone(task["worker_id"])
        self.assertIsNone(task["worker_started_at"])
        self.assertIsNone(task["worker_finished_at"])
        self.assertEqual(task["retry_count"], 0)

    def test_unchanged_task_is_left_intact(self):
        key = tracker.task_id("/src/a.jpg", "work1")
        finished = tracker.new_task("/src/a.jpg", "work1", "M1")
        finished.update(status="finished", worker_id="w1", worker_finished_at="F", retry_count=2)
        tasks = {key: finished}
        tracker.ensure_tasks({"/src/a.jpg": {"modified_at": "M1"}}, tasks, ["work1"])
        task = tasks[key]
        self.assertEqual(task["status"], "finished")
        self.assertEqual(task["worker_id"], "w1")
        self.assertEqual(task["retry_count"], 2)


# ---------------------------------------------------------------------------
# pending_tasks
# ---------------------------------------------------------------------------


class TestPendingTasks(unittest.TestCase):
    NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def _source(self, modified_at="M1", missing=False):
        src = {"modified_at": modified_at}
        if missing:
            src["missing"] = True
        return {"/src/a.jpg": src}

    def _task(self, status, started=None, **overrides):
        t = tracker.new_task("/src/a.jpg", "work1", "M1")
        t["status"] = status
        if started is not None:
            t["worker_started_at"] = started
        t.update(overrides)
        return t

    def test_finished_tasks_are_excluded(self):
        done = self._task("finished", started=self.NOW.isoformat())
        done["worker_finished_at"] = "F"
        result = tracker.pending_tasks(
            self._source(), {"done": done}, stale_after_s=60, now=self.NOW
        )
        self.assertNotIn(done, result)

    def test_stale_running_is_returned_recent_running_is_not(self):
        stale = self._task("running", started=(self.NOW - timedelta(seconds=100)).isoformat())
        recent = self._task("running", started=(self.NOW - timedelta(seconds=5)).isoformat())
        result = tracker.pending_tasks(
            self._source(), {"s": stale, "r": recent}, stale_after_s=60, now=self.NOW
        )
        self.assertIn(stale, result)
        self.assertNotIn(recent, result)

    def test_unparseable_started_falls_back_to_stale(self):
        bad = self._task("running", started="not-a-timestamp")
        result = tracker.pending_tasks(self._source(), {"bad": bad}, stale_after_s=60, now=self.NOW)
        self.assertIn(bad, result)

    def test_missing_source_is_excluded(self):
        orphan = tracker.new_task("/src/missing.jpg", "work1", "M1")
        self.assertNotIn(
            orphan,
            tracker.pending_tasks(self._source(), {"o": orphan}, stale_after_s=60, now=self.NOW),
        )

    def test_missing_flagged_source_is_excluded(self):
        gone = self._task("pending")
        self.assertNotIn(
            gone,
            tracker.pending_tasks(
                self._source(missing=True), {"g": gone}, stale_after_s=60, now=self.NOW
            ),
        )

    def test_input_modified_at_mismatch_is_pending_even_if_finished(self):
        changed = tracker.new_task("/src/a.jpg", "work1", "OLD")  # mismatches source M1
        changed["status"] = "finished"
        result = tracker.pending_tasks(
            self._source(), {"c": changed}, stale_after_s=60, now=self.NOW
        )
        self.assertIn(changed, result)

    def test_running_without_stale_window_is_always_pending(self):
        running = self._task("running", started=(self.NOW - timedelta(seconds=9999)).isoformat())
        self.assertIn(running, tracker.pending_tasks(self._source(), {"r": running}))

    def test_plain_pending_task_is_returned(self):
        pend = self._task("pending")
        self.assertIn(pend, tracker.pending_tasks(self._source(), {"p": pend}))

    def test_work_names_filter_excludes_unwanted(self):
        keep = self._task("pending", work_name="workA")
        drop = self._task("pending", work_name="workB")
        result = tracker.pending_tasks(
            self._source(),
            {"keep": keep, "drop": drop},
            work_names=["workA"],
            stale_after_s=60,
            now=self.NOW,
        )
        self.assertIn(keep, result)
        self.assertNotIn(drop, result)


# ---------------------------------------------------------------------------
# Task lifecycle: claim / fail / finish
# ---------------------------------------------------------------------------


class TestLifecycle(unittest.TestCase):
    def test_claim_task_sets_running_worker_and_start(self):
        t = tracker.new_task("/src/a.jpg", "work1", "M1")
        result = tracker.claim_task(t, "worker@host", when="2026-01-01T00:00:00+00:00")
        self.assertIs(result, t)
        self.assertEqual(t["status"], "running")
        self.assertEqual(t["worker_id"], "worker@host")
        self.assertEqual(t["worker_started_at"], "2026-01-01T00:00:00+00:00")
        self.assertIsNone(t["worker_finished_at"])

    def test_claim_task_defaults_to_a_recent_start_time(self):
        t = tracker.new_task("/src/a.jpg", "work1")
        tracker.claim_task(t, "w")
        self.assertIsInstance(t["worker_started_at"], str)
        datetime.fromisoformat(t["worker_started_at"])  # parseable

    def test_fail_task_records_error_and_stays_reclaimable(self):
        t = tracker.new_task("/src/a.jpg", "work1", "M1")
        result = tracker.fail_task(t, error="boom", when="2026-01-01T00:00:01+00:00")
        self.assertIs(result, t)
        self.assertEqual(t["status"], "error")
        self.assertEqual(t["retry_count"], 1)
        self.assertEqual(t["worker_finished_at"], "2026-01-01T00:00:01+00:00")
        self.assertEqual(t["last_error"], "boom")
        self.assertEqual(t["last_error_at"], "2026-01-01T00:00:01+00:00")
        # Still re-claimable: a failed task is not finished.
        tracker.claim_task(t, "worker2")
        self.assertEqual(t["status"], "running")

    def test_fail_task_increments_retry_count(self):
        t = tracker.new_task("/src/a.jpg", "work1")
        tracker.fail_task(t, error="first")
        tracker.fail_task(t, error="second")
        self.assertEqual(t["retry_count"], 2)

    def test_fail_task_without_error_adds_no_last_error(self):
        t = tracker.new_task("/src/a.jpg", "work1")
        tracker.fail_task(t)
        self.assertEqual(t["status"], "error")
        self.assertNotIn("last_error", t)
        self.assertNotIn("last_error_at", t)

    def test_fail_task_stringifies_non_string_error(self):
        t = tracker.new_task("/src/a.jpg", "work1")
        tracker.fail_task(t, error=RuntimeError("kaboom"))
        self.assertEqual(t["last_error"], "kaboom")

    def test_finish_task_records_completion_and_pops_error(self):
        t = tracker.new_task("/src/a.jpg", "work1", "M1")
        t["last_error"] = "boom"
        t["last_error_at"] = "2026-01-01T00:00:01+00:00"
        result = tracker.finish_task(t, "M2", when="2026-01-01T00:00:02+00:00")
        self.assertIs(result, t)
        self.assertEqual(t["status"], "finished")
        self.assertEqual(t["input_modified_at"], "M2")
        self.assertEqual(t["worker_finished_at"], "2026-01-01T00:00:02+00:00")
        self.assertNotIn("last_error", t)
        self.assertNotIn("last_error_at", t)

    def test_finish_task_defaults_to_a_recent_finish_time(self):
        t = tracker.new_task("/src/a.jpg", "work1")
        tracker.finish_task(t, "M2")
        self.assertIsInstance(t["worker_finished_at"], str)
        datetime.fromisoformat(t["worker_finished_at"])  # parseable

    def test_finish_task_without_error_does_not_raise(self):
        t = tracker.new_task("/src/a.jpg", "work1")
        tracker.finish_task(t, "M2", when="2026-01-01T00:00:02+00:00")
        self.assertNotIn("last_error", t)


# ---------------------------------------------------------------------------
# tally / build_summary
# ---------------------------------------------------------------------------


class TestTallyAndSummary(unittest.TestCase):
    @staticmethod
    def _data():
        sources = {"/a.jpg": {"modified_at": "M"}, "/b.jpg": {"modified_at": "M"}}
        tasks = {
            "t1": {"work_name": "work1", "status": "finished"},
            "t2": {"work_name": "work1", "status": "pending"},
            "t3": {"work_name": "work2", "status": "finished"},
            "t4": {"status": "pending"},  # no work_name -> "unknown"
        }
        return sources, tasks

    def test_tally_counts_states_and_per_work(self):
        sources, tasks = self._data()
        counts = tracker.tally(sources, tasks)
        self.assertEqual(counts["sources"], 2)
        self.assertEqual(counts["tasks"], 4)
        self.assertEqual(counts["finished"], 2)
        self.assertEqual(counts["pending"], 2)
        self.assertEqual(counts["by_work"]["work1"], {"finished": 1, "pending": 1})
        self.assertEqual(counts["by_work"]["work2"], {"finished": 1, "pending": 0})
        self.assertEqual(counts["by_work"]["unknown"], {"finished": 0, "pending": 1})

    def test_build_summary_enriches_with_run_status_and_counters(self):
        sources, tasks = self._data()
        summary = tracker.build_summary(
            sources,
            tasks,
            count_param=5,
            total=10,
            new_this_run=2,
            processed_this_run=1,
            errors_this_run=3,
            status="ok",
        )
        self.assertEqual(summary["last_count_param"], 5)
        self.assertEqual(summary["total_files"], 10)
        self.assertEqual(summary["processed"], 2)
        self.assertEqual(summary["unprocessed"], 2)
        self.assertEqual(summary["new_this_run"], 2)
        self.assertEqual(summary["processed_this_run"], 1)
        self.assertEqual(summary["errors_this_run"], 3)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["task_counts"], tracker.tally(sources, tasks)["by_work"])
        datetime.fromisoformat(summary["last_run_at"])  # a real timestamp

    def test_build_summary_defaults_run_scoped_counters_to_zero(self):
        sources, tasks = self._data()
        summary = tracker.build_summary(sources, tasks, 5, 10, status="done")
        self.assertEqual(summary["new_this_run"], 0)
        self.assertEqual(summary["processed_this_run"], 0)
        self.assertEqual(summary["errors_this_run"], 0)
        self.assertEqual(summary["status"], "done")


# ---------------------------------------------------------------------------
# telemetry_from_tracker
# ---------------------------------------------------------------------------


class TestTelemetry(unittest.TestCase):
    def test_only_finished_tasks_with_a_finish_time_become_rows(self):
        sources = {"/a.jpg": {"filename": "a.jpg"}, "/b.jpg": {"filename": "b.jpg"}}
        tasks = {
            "t1": {
                "source_key": "/a.jpg",
                "work_name": "work1",
                "worker_id": "w1",
                "status": "finished",
                "worker_finished_at": "2026-01-01T00:00:00+00:00",
            },
            "t2": {
                "source_key": "/b.jpg",
                "work_name": "work2",
                "worker_id": "w2",
                "status": "finished",
                "worker_finished_at": "2026-01-01T00:00:10+00:00",
            },
            "t3": {
                "source_key": "/b.jpg",
                "work_name": "work1",
                "worker_id": "w3",
                "status": "finished",
                "worker_finished_at": "2026-01-01T00:00:05+00:00",
            },
            "running": {  # not finished -> dropped
                "source_key": "/c.jpg",
                "work_name": "work1",
                "status": "running",
                "worker_finished_at": None,
            },
            "no_time": {  # finished but no finish time -> dropped
                "source_key": "/d.jpg",
                "work_name": "work1",
                "status": "finished",
            },
        }
        rows = tracker.telemetry_from_tracker(tasks, sources)
        self.assertEqual(
            [r["timestamp"] for r in rows],
            [
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:05+00:00",
                "2026-01-01T00:00:10+00:00",
            ],
        )
        first = rows[0]
        self.assertEqual(first["filename"], "a.jpg")
        self.assertEqual(first["source_key"], "/a.jpg")
        self.assertEqual(first["work_name"], "work1")
        self.assertEqual(first["worker_id"], "w1")

    def test_default_sources_gives_none_filename(self):
        tasks = {
            "t": {
                "source_key": "/x.jpg",
                "work_name": "w",
                "worker_id": "wx",
                "status": "finished",
                "worker_finished_at": "2026-01-01T00:00:00+00:00",
            }
        }
        rows = tracker.telemetry_from_tracker(tasks)
        self.assertEqual(rows[0]["filename"], None)
        self.assertEqual(rows[0]["source_key"], "/x.jpg")


if __name__ == "__main__":
    unittest.main()

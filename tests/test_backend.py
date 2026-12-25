"""Orchestration + helper coverage for the per-source work runner (issue #71).

``backend.py`` is the queue runner that sits in front of the per-source works
(work1..work4): it claims tasks, executes the configured handlers, appends their
JSONL results / writes their files, enforces the ``--count`` limit and the
``--until`` deadline, and checkpoints the ledger after every task. A regression in
``resolve_deadline``, the count-limit loop, or ``run_task``'s error handling would
silently drop, double-process, or corrupt the ledger, so it needs its own suite.

The suite is hermetic: the pure helpers (``resolve_deadline``, ``list_images``,
``work_by_name``, ``append_result``) are tested in isolation, and the heavier
``run_task`` / ``run`` orchestration is driven with *mocked handlers* so no real
Ollama or vision call is ever made. The workspace is redirected into a throwaway
temp dir via ``config_loader.WORKSPACE_DIR`` / ``ROOT_CONFIG_PATH`` (the same
pattern as ``tests/test_integration.py``) so the real ``./.workspace`` is never
touched. The ``fcntl``-based lock tests skip gracefully on platforms without
``fcntl.flock``.
"""

import argparse
import contextlib
import fcntl
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import backend  # noqa: E402
import config_loader  # noqa: E402

# Keep the suite hermetic whatever the class-execution order: a NullHandler on
# the root logger makes the logging.basicConfig() in backend.main() a no-op
# under test, so the runner's log records never leak to the console (issue
# #147). Tests that assert on log records use self.assertLogs(), which captures
# on the named logger directly and is immune to this.
logging.getLogger().addHandler(logging.NullHandler())

_HAS_FLOCK = hasattr(fcntl, "flock")

# A single, valid per-source work (JSONL output) -- the minimal work set the run
# tests use so each source yields exactly one task.
WORK1 = {
    "name": "work1",
    "scope": "per_source",
    "handler": "work1",
    "output": "jsonl",
    "result_file": "work1_generic.jsonl",
}

# A second enabled per-source work (issue #176): one image with both works
# yields two independent tasks, so the count/deadline budgets can be observed
# applying per task rather than per source.
WORK2 = {
    "name": "work2",
    "scope": "per_source",
    "handler": "work2",
    "output": "jsonl",
    "result_file": "work2_generic.jsonl",
}


def _ok_handler(calls):
    """A fake per-source handler that records the source and returns a result."""

    def fake(source, config):
        calls.append(source["source_key"])
        return {"source_key": source["source_key"], "output": {"answer": "ok"}}

    return fake


def _recording_handler(calls, work_name):
    """A fake per-source handler that records (source basename, work name)."""

    def fake(source, config):
        calls.append((os.path.basename(source["source_key"]), work_name))
        return {"source_key": source["source_key"], "output": {"answer": "ok"}}

    return fake


# ---------------------------------------------------------------------------
# resolve_deadline
# ---------------------------------------------------------------------------


class TestResolveDeadline(unittest.TestCase):
    def test_none_and_empty_return_none(self):
        self.assertIsNone(backend.resolve_deadline(None))
        self.assertIsNone(backend.resolve_deadline(""))

    def test_valid_time_yields_a_datetime_at_that_hour(self):
        deadline = backend.resolve_deadline("06:00")
        self.assertIsInstance(deadline, datetime)
        self.assertEqual(
            (deadline.hour, deadline.minute, deadline.second, deadline.microsecond),
            (6, 0, 0, 0),
        )

    def test_past_time_rolls_to_next_day(self):
        fixed_now = datetime(2026, 1, 1, 12, 0, 0)
        fake_dt = mock.Mock()
        fake_dt.now.return_value = fixed_now
        with mock.patch.object(backend, "datetime", fake_dt):
            deadline = backend.resolve_deadline("00:00")
        self.assertEqual(deadline, datetime(2026, 1, 2, 0, 0, 0))

    def test_future_time_is_not_rolled(self):
        fixed_now = datetime(2026, 1, 1, 12, 0, 0)
        fake_dt = mock.Mock()
        fake_dt.now.return_value = fixed_now
        with mock.patch.object(backend, "datetime", fake_dt):
            deadline = backend.resolve_deadline("23:00")
        self.assertEqual(deadline, datetime(2026, 1, 1, 23, 0, 0))

    def test_time_equal_to_now_rolls_to_next_day(self):
        # A deadline that is not strictly in the future is treated as past.
        fixed_now = datetime(2026, 1, 1, 12, 0, 0)
        fake_dt = mock.Mock()
        fake_dt.now.return_value = fixed_now
        with mock.patch.object(backend, "datetime", fake_dt):
            deadline = backend.resolve_deadline("12:00")
        self.assertEqual(deadline, datetime(2026, 1, 2, 12, 0, 0))

    def test_invalid_values_raise_value_error(self):
        for bad in ("24:00", "abc", "12:60", "25:00", "6", "::", "1:2:3", "06:"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                backend.resolve_deadline(bad)


# ---------------------------------------------------------------------------
# list_images
# ---------------------------------------------------------------------------


class TestListImages(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="backend-list-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.exts = {"jpg", "jpeg", "png", "heic"}

    def _mk(self, name, mtime=None, content=b"img"):
        path = os.path.join(self.d, name)
        with open(path, "wb") as fh:
            fh.write(content)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def _names(self, result):
        return [os.path.basename(p) for p in result]

    def test_filters_debris_dotfiles_and_unsupported_sorted_newest_first(self):
        self._mk("old.jpg", mtime=1000)
        self._mk("img.heic", mtime=2000)
        self._mk("photo.jpg", mtime=3000)  # newest
        self._mk("notes.txt")  # unsupported extension
        self._mk(".hidden.jpg")  # dotfile
        self._mk("photo.tmpresize.jpg")  # pipeline debris
        result = backend.list_images(self.d, self.exts)
        self.assertEqual(self._names(result), ["photo.jpg", "img.heic", "old.jpg"])

    def test_walks_a_list_of_directories(self):
        d2 = tempfile.mkdtemp(prefix="backend-list2-")
        self.addCleanup(shutil.rmtree, d2, ignore_errors=True)
        self._mk("a.jpg", mtime=1000)
        b = os.path.join(d2, "b.jpg")
        with open(b, "wb") as fh:
            fh.write(b"img")
        os.utime(b, (2000, 2000))  # b newer than a
        result = backend.list_images([self.d, d2], {"jpg"})
        self.assertEqual(self._names(result), ["b.jpg", "a.jpg"])

    def test_empty_directory_yields_nothing(self):
        self.assertEqual(backend.list_images(self.d, self.exts), [])

    def test_follows_a_symlinked_root_like_a_network_mountpoint(self):
        # A NFS/SMB share appears as a directory (or a symlink to one) at the
        # configured path; the walk must reach files beneath it (issue #68).
        self._mk("a.jpg", mtime=1000)
        os.makedirs(os.path.join(self.d, "sub", "deeper"))
        deep = os.path.join(self.d, "sub", "deeper", "b.png")
        with open(deep, "wb") as fh:
            fh.write(b"img")
        link = self.d + "-link"
        os.symlink(self.d, link)
        self.addCleanup(os.unlink, link)
        result = backend.list_images(link, self.exts)
        self.assertEqual(sorted(self._names(result)), ["a.jpg", "b.png"])


# ---------------------------------------------------------------------------
# source_dir_warnings (issue #68)
# ---------------------------------------------------------------------------


class TestSourceDirWarnings(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="backend-warn-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)

    def test_healthy_folder_with_images_has_no_warning(self):
        self.assertEqual(backend.source_dir_warnings(self.d, ["/x/a.jpg"]), [])

    def test_missing_folder_is_reported(self):
        gone = os.path.join(self.d, "gone")
        warnings = backend.source_dir_warnings(gone, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("does not exist", warnings[0])

    def test_file_instead_of_folder_is_reported(self):
        path = os.path.join(self.d, "file.jpg")
        Path(path).write_bytes(b"x")
        warnings = backend.source_dir_warnings(path, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("not a directory", warnings[0])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root bypasses permissions")
    def test_unreadable_folder_is_reported(self):
        locked = os.path.join(self.d, "locked")
        os.mkdir(locked)
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o700)
        warnings = backend.source_dir_warnings(locked, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("not readable", warnings[0])

    def test_empty_folder_hints_at_an_unmounted_share(self):
        warnings = backend.source_dir_warnings(self.d, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("No supported images", warnings[0])
        self.assertIn("mounted", warnings[0])

    def test_a_list_is_checked_entry_by_entry(self):
        gone = os.path.join(self.d, "gone")
        warnings = backend.source_dir_warnings([self.d, gone], ["/x/a.jpg"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("does not exist", warnings[0])


# ---------------------------------------------------------------------------
# work_by_name
# ---------------------------------------------------------------------------


class TestWorkByName(unittest.TestCase):
    def test_returns_the_matching_work(self):
        config = {"works": [dict(WORK1, name="work1"), {"name": "work2", "handler": "work2"}]}
        self.assertEqual(backend.work_by_name(config, "work1"), config["works"][0])
        self.assertEqual(backend.work_by_name(config, "work2"), config["works"][1])

    def test_unknown_name_returns_none(self):
        config = {"works": [dict(WORK1, name="work1")]}
        self.assertIsNone(backend.work_by_name(config, "nope"))

    def test_missing_works_key_returns_none(self):
        self.assertIsNone(backend.work_by_name({}, "work1"))


# ---------------------------------------------------------------------------
# append_result
# ---------------------------------------------------------------------------


class TestAppendResult(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="backend-append-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)

    def test_creates_parent_and_writes_one_json_line(self):
        path = Path(self.d) / "nested" / "out.jsonl"
        backend.append_result(path, {"a": 1})
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_text(encoding="utf-8").splitlines(), [json.dumps({"a": 1})])

    def test_appends_subsequent_records(self):
        path = Path(self.d) / "out.jsonl"
        backend.append_result(path, {"a": 1})
        backend.append_result(path, {"b": 2})
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records, [{"a": 1}, {"b": 2}])

    def test_unicode_is_not_escaped(self):
        path = Path(self.d) / "out.jsonl"
        backend.append_result(path, {"msg": "héllo"})
        text = path.read_text(encoding="utf-8")
        self.assertIn("héllo", text)
        self.assertNotIn("\\u", text)


# ---------------------------------------------------------------------------
# acquire_lock
# ---------------------------------------------------------------------------


class TestAcquireLock(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="backend-lock-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)

    @unittest.skipUnless(_HAS_FLOCK, "fcntl.flock unavailable on this platform")
    def test_wait_true_acquires_and_writes_pid(self):
        lock_path = Path(self.d) / "nested" / backend.LOCK_NAME
        handle = backend.acquire_lock(lock_path, wait=True)
        self.assertIsNotNone(handle)
        self.addCleanup(handle.close)
        self.assertTrue(lock_path.parent.is_dir(), "parent directory was not created")
        self.assertEqual(os.getpid(), int(lock_path.read_text().strip()))

    @unittest.skipUnless(_HAS_FLOCK, "fcntl.flock unavailable on this platform")
    def test_held_lock_nonblocking_returns_none(self):
        lock_path = Path(self.d) / backend.LOCK_NAME
        held = backend.acquire_lock(lock_path, wait=True)
        self.addCleanup(held.close)
        # A second non-blocking acquire on the held path fails cleanly (no raise).
        self.assertIsNone(backend.acquire_lock(lock_path, wait=False))
        # Once the holder releases, a fresh acquire succeeds again.
        held.close()
        freed = backend.acquire_lock(lock_path, wait=True)
        self.assertIsNotNone(freed)
        freed.close()


# ---------------------------------------------------------------------------
# run_task
# ---------------------------------------------------------------------------


class TestRunTask(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="backend-runtask-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.env_dir = Path(self.d) / "env"
        self.env_dir.mkdir()
        self.config = {
            "env_dir": self.env_dir,
            "thumbnails_dir": self.env_dir / "thumbnails",
        }

    def _source(self, name="a.jpg"):
        return {"filename": name, "source_key": os.path.join("/src", name), "modified_at": "M1"}

    def _task(self, work_name):
        return {"source_key": "/src/a.jpg", "work_name": work_name, "status": "pending"}

    def test_work4_success_writes_thumbnail_and_returns_true(self):
        def fake_work4(source, config):
            thumb = Path(config["thumbnails_dir"]) / (Path(source["filename"]).stem + ".jpg")
            thumb.parent.mkdir(parents=True, exist_ok=True)
            thumb.write_bytes(b"thumbnail-bytes")
            return True

        work = {"name": "work4", "handler": "work4"}
        task = self._task("work4")
        with mock.patch.object(backend, "HANDLERS", {"work4": fake_work4}):
            ok, elapsed = backend.run_task(self._source(), task, work, self.config, "worker@host")
        self.assertTrue(ok)
        self.assertGreaterEqual(elapsed, 0.0)
        self.assertEqual(task["status"], "finished")
        self.assertTrue((self.config["thumbnails_dir"] / "a.jpg").is_file())

    def test_work4_failure_is_recorded(self):
        work = {"name": "work4", "handler": "work4"}
        task = self._task("work4")
        with mock.patch.object(backend, "HANDLERS", {"work4": lambda s, c: False}):
            ok, _ = backend.run_task(self._source(), task, work, self.config, "worker@host")
        self.assertFalse(ok)
        self.assertEqual(task["status"], "error")
        self.assertEqual(task["retry_count"], 1)
        self.assertIn("thumbnail generation failed", task["last_error"])

    def test_unknown_handler_is_recorded(self):
        work = {"name": "work9", "handler": "work9"}
        task = self._task("work9")
        with mock.patch.object(backend, "HANDLERS", {"work1": _ok_handler([])}):
            ok, _ = backend.run_task(self._source(), task, work, self.config, "worker@host")
        self.assertFalse(ok)
        self.assertEqual(task["status"], "error")
        self.assertIn("unknown work handler", task["last_error"])

    def test_output_error_is_raised_and_recorded(self):
        def failing(source, config):
            return {"source_key": source["source_key"], "output": {"error": "vision boom"}}

        work = dict(WORK1, result_file="work1_generic.jsonl")
        task = self._task("work1")
        with mock.patch.object(backend, "HANDLERS", {"work1": failing}):
            ok, _ = backend.run_task(self._source(), task, work, self.config, "worker@host")
        self.assertFalse(ok)
        self.assertEqual(task["status"], "error")
        self.assertEqual(task["last_error"], "vision boom")

    def test_success_appends_a_jsonl_line(self):
        work = dict(WORK1, result_file="work1_generic.jsonl")
        task = self._task("work1")
        handler = _ok_handler([])
        with mock.patch.object(backend, "HANDLERS", {"work1": handler}):
            ok, _ = backend.run_task(self._source(), task, work, self.config, "worker@host")
        self.assertTrue(ok)
        self.assertEqual(task["status"], "finished")
        result_file = self.config["env_dir"] / "work1_generic.jsonl"
        records = [
            json.loads(line) for line in result_file.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(records, [{"source_key": "/src/a.jpg", "output": {"answer": "ok"}}])

    def test_handler_exception_is_caught_and_recorded(self):
        def boom(source, config):
            raise OSError("disk died")

        work = dict(WORK1, result_file="work1.jsonl")
        task = self._task("work1")
        with mock.patch.object(backend, "HANDLERS", {"work1": boom}):
            ok, _ = backend.run_task(self._source(), task, work, self.config, "worker@host")
        self.assertFalse(ok)
        self.assertEqual(task["status"], "error")
        self.assertIn("disk died", task["last_error"])


# ---------------------------------------------------------------------------
# save_progress
# ---------------------------------------------------------------------------


class TestSaveProgress(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="backend-savep-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.config = {"tracker_path": Path(self.d) / "_tracker.json"}

    def test_persists_the_run_summary(self):
        backend.save_progress(
            self.config,
            {"s1": {"filename": "a.jpg"}},
            {},
            count_limit=5,
            total=3,
            new_count=1,
            processed=2,
            errors=0,
            status="completed",
        )
        data = json.loads(self.config["tracker_path"].read_text(encoding="utf-8"))
        self.assertEqual(data["runs"]["status"], "completed")
        self.assertEqual(data["runs"]["last_count_param"], 5)
        self.assertEqual(data["runs"]["total_files"], 3)
        self.assertEqual(data["runs"]["new_this_run"], 1)
        self.assertEqual(data["runs"]["processed_this_run"], 2)
        self.assertEqual(data["runs"]["errors_this_run"], 0)
        self.assertIn("last_run_at", data["runs"])


# ---------------------------------------------------------------------------
# _ordered_pending_tasks (issue #176)
# ---------------------------------------------------------------------------


class TestOrderedPendingTasks(unittest.TestCase):
    """The flat execution order ``run`` feeds its single task loop."""

    def test_groups_by_source_and_orders_sources_by_images(self):
        a1 = {"source_key": "a.jpg", "work_name": "work1"}
        a2 = {"source_key": "a.jpg", "work_name": "work2"}
        b1 = {"source_key": "b.jpg", "work_name": "work1"}
        wanted = [a1, b1, a2]  # tracker insertion order, not source order
        ordered = backend._ordered_pending_tasks(wanted, ["b.jpg", "a.jpg"])
        # Newest image (b) first; within a source the wanted order is kept.
        self.assertEqual(ordered, [b1, a1, a2])

    def test_repeated_image_paths_emit_each_source_once(self):
        first = {"source_key": "a.jpg", "work_name": "work1"}
        second = {"source_key": "b.jpg", "work_name": "work1"}
        ordered = backend._ordered_pending_tasks([first, second], ["a.jpg", "b.jpg", "a.jpg"])
        self.assertEqual(ordered, [first, second])

    def test_tasks_of_undiscovered_sources_are_skipped(self):
        kept = {"source_key": "a.jpg", "work_name": "work1"}
        gone = {"source_key": "gone.jpg", "work_name": "work1"}
        ordered = backend._ordered_pending_tasks([gone, kept], ["a.jpg"])
        self.assertEqual(ordered, [kept])

    def test_empty_wanted_yields_nothing(self):
        self.assertEqual(backend._ordered_pending_tasks([], ["a.jpg"]), [])


# ---------------------------------------------------------------------------
# run (orchestration)
# ---------------------------------------------------------------------------


class _RunCase(unittest.TestCase):
    """Shared setup: a temp workspace + source folder, workspace globals redirected."""

    def setUp(self):
        self._saved = (config_loader.WORKSPACE_DIR, config_loader.ROOT_CONFIG_PATH)
        self.base = Path(tempfile.mkdtemp(prefix="backend-run-"))
        self.addCleanup(shutil.rmtree, str(self.base), ignore_errors=True)
        # Restore the module globals first, then tear the temp dir down (LIFO).
        self.addCleanup(setattr, config_loader, "WORKSPACE_DIR", self._saved[0])
        self.addCleanup(setattr, config_loader, "ROOT_CONFIG_PATH", self._saved[1])

    def _workspace(self, works, source_count=3, processed_limit=0):
        workspace = self.base / "workspace"
        env = "runtest"
        env_dir = workspace / env
        env_dir.mkdir(parents=True)
        source_dir = self.base / "images"
        source_dir.mkdir()
        for i in range(source_count):
            pic = source_dir / f"img{i:02d}.jpg"
            pic.write_bytes(b"jpeg-data")
            os.utime(pic, (1000 + i, 1000 + i))  # deterministic newest-first order
        cfg = {"works": works, "processed_limit": processed_limit, "source_dir": str(source_dir)}
        (env_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        config_loader.WORKSPACE_DIR = workspace
        config_loader.ROOT_CONFIG_PATH = workspace / "config.json"
        return env_dir, source_dir

    def _args(self, source_dir, *, count=None, until=None, wait=False):
        return argparse.Namespace(
            env="runtest", screenshot_dir=str(source_dir), count=count, until=until, wait=wait
        )

    @staticmethod
    def _read_tracker(env_dir):
        return json.loads((env_dir / "_tracker.json").read_text(encoding="utf-8"))


class TestRun(_RunCase):
    def test_count_limit_stops_the_loop_early(self):
        calls = []
        env_dir, source_dir = self._workspace([WORK1], source_count=3)
        args = self._args(source_dir, count=1)
        with (
            mock.patch.object(backend, "HANDLERS", {"work1": _ok_handler(calls)}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(args)
        self.assertEqual(rc, 0)
        # Exactly one source's task ran; the remaining two stayed pending.
        self.assertEqual(len(calls), 1)
        tasks = self._read_tracker(env_dir)["tasks"]
        finished = sum(1 for t in tasks.values() if t["status"] == "finished")
        pending = sum(1 for t in tasks.values() if t["status"] == "pending")
        self.assertEqual(finished, 1)
        self.assertEqual(pending, 2)
        self.assertEqual(self._read_tracker(env_dir)["runs"]["processed_this_run"], 1)

    def test_no_limit_processes_every_source(self):
        calls = []
        env_dir, source_dir = self._workspace([WORK1], source_count=3, processed_limit=0)
        args = self._args(source_dir, count=None)
        with (
            mock.patch.object(backend, "HANDLERS", {"work1": _ok_handler(calls)}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        data = self._read_tracker(env_dir)
        finished = sum(1 for t in data["tasks"].values() if t["status"] == "finished")
        self.assertEqual(finished, 3)
        self.assertEqual(data["runs"]["status"], "completed")

    def test_uses_config_source_dir_when_flag_omitted(self):
        calls = []
        env_dir, source_dir = self._workspace([WORK1], source_count=2)
        args = self._args(source_dir, count=None)
        args.screenshot_dir = None  # exercise the ``else config["source_dir"]`` branch
        with (
            mock.patch.object(backend, "HANDLERS", {"work1": _ok_handler(calls)}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)

    def test_warns_when_source_dir_is_empty(self):
        env_dir, source_dir = self._workspace([WORK1], source_count=0)
        with (
            mock.patch.object(backend, "HANDLERS", {"work1": _ok_handler([])}),
            self.assertLogs("backend", level="WARNING") as logs,
        ):
            rc = backend.run(self._args(source_dir))
        self.assertEqual(rc, 0)
        self.assertIn("No supported images found", "\n".join(logs.output))

    def test_no_warning_when_source_dir_has_images(self):
        env_dir, source_dir = self._workspace([WORK1], source_count=1)
        err = io.StringIO()
        with (
            mock.patch.object(backend, "HANDLERS", {"work1": _ok_handler([])}),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            backend.run(self._args(source_dir))
        self.assertNotIn("WARNING", err.getvalue())

    def test_deadline_stops_before_the_next_task(self):
        calls = []
        env_dir, source_dir = self._workspace([WORK1], source_count=3)
        args = self._args(source_dir, until="00:00")
        past = datetime.now() - timedelta(days=1)
        with (
            mock.patch.object(backend, "resolve_deadline", return_value=past),
            mock.patch.object(backend, "HANDLERS", {"work1": _ok_handler(calls)}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [], "no task should run once the deadline has passed")
        data = self._read_tracker(env_dir)
        self.assertEqual(data["runs"]["status"], "deadline-reached")
        self.assertEqual(data["runs"]["processed_this_run"], 0)
        self.assertTrue(all(t["status"] != "finished" for t in data["tasks"].values()))

    def test_progress_is_checkpointed_after_each_task(self):
        calls = []
        env_dir, source_dir = self._workspace([WORK1], source_count=2)
        args = self._args(source_dir, count=1)
        with (
            mock.patch.object(backend, "HANDLERS", {"work1": _ok_handler(calls)}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            backend.run(args)
        tracker_file = env_dir / "_tracker.json"
        self.assertTrue(tracker_file.is_file())
        runs = self._read_tracker(env_dir)["runs"]
        for key in ("last_run_at", "status", "processed_this_run", "last_count_param"):
            self.assertIn(key, runs)

    def test_second_writer_with_held_lock_returns_zero(self):
        env_dir, source_dir = self._workspace([WORK1], source_count=1)
        held = backend.acquire_lock(env_dir / backend.LOCK_NAME, wait=True)
        self.addCleanup(held.close)
        args = self._args(source_dir, wait=False)
        with contextlib.redirect_stderr(io.StringIO()):
            rc = backend.run(args)
        self.assertEqual(rc, 0, "a held lock must make run() exit cleanly with 0")

    def test_count_limit_applies_per_task_not_per_source(self):
        # Issue #176: one image with two enabled works yields two independent
        # tasks; --count 1 must execute exactly one task, not both, and the next
        # run must resume the unstarted one.
        calls = []
        env_dir, source_dir = self._workspace([WORK1, WORK2], source_count=1)
        handlers = {
            "work1": _recording_handler(calls, "work1"),
            "work2": _recording_handler(calls, "work2"),
        }
        with (
            mock.patch.object(backend, "HANDLERS", handlers),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(self._args(source_dir, count=1))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [("img00.jpg", "work1")], "exactly one task ran")
        data = self._read_tracker(env_dir)
        by_work = {t["work_name"]: t["status"] for t in data["tasks"].values()}
        self.assertEqual(by_work, {"work1": "finished", "work2": "pending"})
        self.assertEqual(data["runs"]["processed_this_run"], 1)
        self.assertEqual(data["runs"]["status"], "completed")
        # The unstarted task stays pending; the next run can process it.
        resumed = []
        with (
            mock.patch.object(
                backend,
                "HANDLERS",
                {
                    "work1": _recording_handler(resumed, "work1"),
                    "work2": _recording_handler(resumed, "work2"),
                },
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(self._args(source_dir, count=None))
        self.assertEqual(rc, 0)
        self.assertEqual(resumed, [("img00.jpg", "work2")])
        data = self._read_tracker(env_dir)
        by_work = {t["work_name"]: t["status"] for t in data["tasks"].values()}
        self.assertEqual(by_work, {"work1": "finished", "work2": "finished"})
        self.assertEqual(data["runs"]["processed_this_run"], 1)

    def test_count_limit_orders_tasks_newest_image_first(self):
        # Issue #176: with multiple images and two works, exactly ``count``
        # tasks execute in newest-image-first order; the next run resumes the
        # unstarted task.
        calls = []
        env_dir, source_dir = self._workspace([WORK1, WORK2], source_count=2)
        handlers = {
            "work1": _recording_handler(calls, "work1"),
            "work2": _recording_handler(calls, "work2"),
        }
        with (
            mock.patch.object(backend, "HANDLERS", handlers),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(self._args(source_dir, count=3))
        self.assertEqual(rc, 0)
        # img01 (mtime 1001) is newer than img00 (mtime 1000): both of img01's
        # tasks run first, then the first of img00's -- three in total.
        self.assertEqual(
            calls,
            [("img01.jpg", "work1"), ("img01.jpg", "work2"), ("img00.jpg", "work1")],
        )
        data = self._read_tracker(env_dir)
        finished = sum(1 for t in data["tasks"].values() if t["status"] == "finished")
        pending = sum(1 for t in data["tasks"].values() if t["status"] == "pending")
        self.assertEqual((finished, pending), (3, 1))
        self.assertEqual(data["runs"]["processed_this_run"], 3)
        resumed = []
        with (
            mock.patch.object(
                backend,
                "HANDLERS",
                {
                    "work1": _recording_handler(resumed, "work1"),
                    "work2": _recording_handler(resumed, "work2"),
                },
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(self._args(source_dir, count=None))
        self.assertEqual(rc, 0)
        self.assertEqual(resumed, [("img00.jpg", "work2")])
        data = self._read_tracker(env_dir)
        finished = sum(1 for t in data["tasks"].values() if t["status"] == "finished")
        self.assertEqual(finished, 4)
        self.assertEqual(data["runs"]["processed_this_run"], 1)

    def test_deadline_crossed_during_a_task_blocks_the_next_task(self):
        # Issue #176: the deadline is re-checked immediately before every task,
        # so a deterministic clock that crosses it inside the first worker keeps
        # the second worker of the same image from ever starting -- without
        # interrupting the running handler -- and the run ends deadline-reached.
        calls = []
        env_dir, source_dir = self._workspace([WORK1, WORK2], source_count=1)
        deadline = datetime(2026, 1, 1, 12, 0, 0)

        class _Clock:
            """Mutable stand-in for ``backend.datetime.now``."""

            def __init__(self, value):
                self.value = value

            def now(self):
                return self.value

        clock = _Clock(deadline - timedelta(minutes=5))

        def crossing_handler(source, config):
            calls.append((os.path.basename(source["source_key"]), "work1"))
            clock.value = deadline + timedelta(minutes=1)  # deadline crossed mid-task
            return {"source_key": source["source_key"], "output": {"answer": "ok"}}

        fake_datetime = mock.Mock()
        fake_datetime.now.side_effect = clock.now
        with (
            mock.patch.object(backend, "resolve_deadline", return_value=deadline),
            mock.patch.object(backend, "datetime", fake_datetime),
            mock.patch.object(
                backend,
                "HANDLERS",
                {"work1": crossing_handler, "work2": _recording_handler(calls, "work2")},
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(self._args(source_dir))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [("img00.jpg", "work1")], "the second worker must never start")
        data = self._read_tracker(env_dir)
        self.assertEqual(data["runs"]["status"], "deadline-reached")
        self.assertEqual(data["runs"]["processed_this_run"], 1)
        by_work = {t["work_name"]: t["status"] for t in data["tasks"].values()}
        self.assertEqual(by_work, {"work1": "finished", "work2": "pending"})
        # The unstarted task stays pending; a later run (no deadline) resumes it.
        resumed = []
        with (
            mock.patch.object(
                backend,
                "HANDLERS",
                {
                    "work1": _recording_handler(resumed, "work1"),
                    "work2": _recording_handler(resumed, "work2"),
                },
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(self._args(source_dir))
        self.assertEqual(rc, 0)
        self.assertEqual(resumed, [("img00.jpg", "work2")])

    def test_failed_attempt_counts_toward_the_count_limit(self):
        # Issue #176: failures are attempts too -- with count=1 a failing first
        # task consumes the only slot, so the second task never starts and the
        # error is persisted on the task.
        calls = []
        env_dir, source_dir = self._workspace([WORK1, WORK2], source_count=1)

        def failing_handler(source, config):
            calls.append((os.path.basename(source["source_key"]), "work1"))
            raise OSError("vision boom")

        handlers = {
            "work1": failing_handler,
            "work2": _recording_handler(calls, "work2"),
        }
        with (
            mock.patch.object(backend, "HANDLERS", handlers),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = backend.run(self._args(source_dir, count=1))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [("img00.jpg", "work1")])
        data = self._read_tracker(env_dir)
        self.assertEqual(data["runs"]["processed_this_run"], 1)
        self.assertEqual(data["runs"]["errors_this_run"], 1)
        by_work = {t["work_name"]: t for t in data["tasks"].values()}
        self.assertEqual(by_work["work1"]["status"], "error")
        self.assertEqual(by_work["work1"]["retry_count"], 1)
        self.assertIn("vision boom", by_work["work1"]["last_error"])
        self.assertEqual(by_work["work2"]["status"], "pending")


# ---------------------------------------------------------------------------
# main (argparse entry point)
# ---------------------------------------------------------------------------


class TestMain(unittest.TestCase):
    def test_parses_args_and_runs(self):
        with (
            mock.patch("sys.argv", ["backend.py", "-env", "x", "--count", "2", "--until", "06:00"]),
            mock.patch.object(backend, "run", return_value=0) as run_mock,
            self.assertRaises(SystemExit) as ctx,
        ):
            backend.main()
        self.assertEqual(ctx.exception.code, 0)
        run_mock.assert_called_once()
        passed = run_mock.call_args.args[0]
        self.assertEqual(passed.env, "x")
        self.assertEqual(passed.count, 2)
        self.assertEqual(passed.until, "06:00")

    def test_value_error_from_run_surfaces_via_parser_error(self):
        with (
            mock.patch("sys.argv", ["backend.py", "--until", "24:00"]),
            mock.patch.object(backend, "run", side_effect=ValueError("bad time")),
            self.assertRaises(SystemExit),
        ):
            backend.main()


if __name__ == "__main__":
    unittest.main()

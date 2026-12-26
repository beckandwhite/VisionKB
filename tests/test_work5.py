"""Behavioural coverage for work5 -- the exact-duplicate producer (issue #74).

``work5`` scans a source folder, groups files by SHA-256 and atomically writes a
``duplicatefinder.jsonl`` artifact. The dedup logic is pure (no Ollama, no
Pillow), so the suite is fully hermetic: every fake image set is built in a
per-test temporary directory (the ``unittest`` equivalent of pytest's
``tmp_path`` fixture -- ``setUp`` makes one via :func:`tempfile.mkdtemp` and
``addCleanup`` removes it), and ``main`` is driven with a patched
``config_loader.resolve_environment`` so it never touches the real
``.workspace/``.

Covered:
    * ``list_images``    -- delegation to the shared discovery walk, ordering,
                            debris/dotfile exclusion, and the list-of-dirs form.
    * ``hash_file``      -- digest equals ``hashlib.sha256`` of the bytes, and a
                            multi-chunk read (default 1 MiB, tiny and single-shot
                            chunk sizes) agrees with a single-shot read.
    * ``similarity_groups`` -- identical bytes share one group; the
                            "keep only groups with > 1 member" invariant; a file
                            that vanishes before hashing is skipped, not crashed;
                            and every skipped source (stat/hash OSError) emits one
                            WARNING naming the path, operation and exception while
                            the readable groups survive (issue #183).
    * ``write_result``   -- one record per group with the full schema, a unique
                            run_id per call, and an atomic write that leaves no
                            stray temp file on success and cleans it up on error.
    * ``main``           -- the CLI honours the explicit flags and the config
                            defaults, prints the expected summary, and arms the
                            shared timestamp+level log format (mocked, so the
                            process-wide logger is never reconfigured).
"""

import hashlib
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import config_loader  # noqa: E402
import io_util  # noqa: E402
import work5  # noqa: E402

# Keep the suite hermetic whatever the class-execution order: a NullHandler on
# the root logger makes the logging.basicConfig() in work5.main() a no-op under
# test, so the producer's log records never leak to the console (issue #183).
# Tests that assert on log records use self.assertLogs(), which captures on the
# named logger directly and is immune to this.
logging.getLogger().addHandler(logging.NullHandler())


class Work5TestCase(unittest.TestCase):
    """Shared scaffolding: a per-test temp tree (``tmp``) and image helpers."""

    def setUp(self):
        # ``tmp`` is this test's private tree -- the unittest analogue of the
        # pytest ``tmp_path`` fixture the issue names.
        self.tmp = Path(tempfile.mkdtemp(prefix="work5-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)

    def _write(self, parent, name, data):
        """Create ``parent/name`` with ``data`` bytes and return its Path."""
        path = parent / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def _identical_pair(self, parent, data=b"identical-bytes" * 50):
        """Two files with identical bytes plus the bytes that produced them."""
        a = self._write(parent, "dup_a.jpg", data)
        b = self._write(parent, "dup_b.jpg", data)
        return a, b, data

    def _distinct_files(self, parent, count=3):
        """``count`` files, each with its own unique bytes."""
        return [
            self._write(parent, f"uniq_{i}.jpg", f"unique-bytes-{i}".encode() + b"\x00" * 64)
            for i in range(count)
        ]


class TestListImages(Work5TestCase):
    """``list_images`` delegates to the shared, newest_first=False discovery walk."""

    def test_supported_images_only_in_stable_sorted_order(self):
        exts = {"jpg", "png", "jpeg", "heic"}
        # Real, supported images -- mixed case and extensions.
        self._write(self.tmp, "a.jpg", b"img")
        self._write(self.tmp, "b.PNG", b"img")
        self._write(self.tmp, "c.jpeg", b"img")
        # Excluded: unsupported extension, a dotfile, and pipeline debris.
        self._write(self.tmp, "notes.txt", b"txt")
        self._write(self.tmp, ".hidden.jpg", b"img")
        self._write(self.tmp, "leak.tmpresize.jpg", b"img")  # supported ext, temp marker

        result = work5.list_images(str(self.tmp), exts)

        self.assertEqual(
            {os.path.basename(p) for p in result},
            {"a.jpg", "b.PNG", "c.jpeg"},
            "only the real supported images survive",
        )
        self.assertEqual(result, sorted(result), "results are in stable lexical order")
        self.assertTrue(all(os.path.isabs(p) for p in result), "paths are absolute (file_key)")

    def test_walks_a_list_of_directories(self):
        exts = {"jpg", "png"}
        first = self.tmp / "src1"
        second = self.tmp / "src2"
        first.mkdir()
        second.mkdir()
        self._write(first, "one.jpg", b"1")
        self._write(second, "two.png", b"2")

        result = work5.list_images([str(first), str(second)], exts)

        self.assertEqual({os.path.basename(p) for p in result}, {"one.jpg", "two.png"})

    def test_empty_folder_yields_no_paths(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        self.assertEqual(work5.list_images(str(empty), {"jpg"}), [])


class TestHashFile(Work5TestCase):
    """``hash_file`` is a chunked SHA-256 that agrees with a single-shot read."""

    def test_digest_matches_stdlib_for_known_bytes(self):
        data = b"the quick brown fox jumps over the lazy dog"
        path = self._write(self.tmp, "known.jpg", data)
        self.assertEqual(work5.hash_file(str(path)), hashlib.sha256(data).hexdigest())

    def test_empty_file_hashes_like_stdlib(self):
        path = self._write(self.tmp, "empty.jpg", b"")
        self.assertEqual(work5.hash_file(str(path)), hashlib.sha256(b"").hexdigest())

    def test_multi_chunk_read_agrees_with_single_shot(self):
        # 3 MiB + 1 byte: the default 1 MiB chunk size reads it in four pieces.
        data = os.urandom(3 * 1024 * 1024 + 1)
        path = self._write(self.tmp, "big.jpg", data)
        expected = hashlib.sha256(data).hexdigest()
        # Default chunking (multi-chunk), a tiny 1 KiB chunk, and a single-shot
        # chunk size (one read, then the empty-read break) must all agree -- this
        # guards the read loop and its partial-final-chunk boundary.
        self.assertEqual(work5.hash_file(str(path)), expected, "default 1 MiB chunks")
        self.assertEqual(work5.hash_file(str(path), chunk_size=1024), expected, "1 KiB chunks")
        self.assertEqual(
            work5.hash_file(str(path), chunk_size=len(data)), expected, "single-shot read"
        )


class TestSimilarityGroups(Work5TestCase):
    """``similarity_groups`` keeps only SHA-256 groups of more than one member."""

    def test_identical_files_share_one_group_of_size_two(self):
        a, b, data = self._identical_pair(self.tmp, data=b"same" * 128)
        groups = work5.similarity_groups([str(a), str(b)])
        self.assertEqual(len(groups), 1, "identical files collapse to a single group")
        (digest,) = groups
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        members = groups[digest]
        self.assertEqual(len(members), 2)
        self.assertEqual({m["source_key"] for m in members}, {str(a), str(b)})
        self.assertTrue(all(m["size_bytes"] == len(data) for m in members))

    def test_three_identical_files_make_one_group_of_three(self):
        data = b"triplicate" * 64
        a = self._write(self.tmp, "t1.jpg", data)
        b = self._write(self.tmp, "t2.jpg", data)
        c = self._write(self.tmp, "t3.jpg", data)
        groups = work5.similarity_groups([str(a), str(b), str(c)])
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(next(iter(groups.values()))), 3)

    def test_all_distinct_files_produce_no_groups(self):
        files = self._distinct_files(self.tmp, count=4)
        # The core invariant: every group must have > 1 member, so an all-unique
        # set yields nothing.
        self.assertEqual(work5.similarity_groups([str(f) for f in files]), {})

    def test_mixed_set_keeps_only_the_duplicate_group(self):
        a, b, data = self._identical_pair(self.tmp, data=b"same" * 128)
        c = self._write(self.tmp, "solo.jpg", b"different" * 128)
        groups = work5.similarity_groups([str(a), str(b), str(c)])
        self.assertEqual(len(groups), 1, "the lone distinct file is excluded")
        members = next(iter(groups.values()))
        self.assertEqual(len(members), 2)
        self.assertNotIn(str(c), {m["source_key"] for m in members})

    def test_file_missing_before_hashing_is_skipped_not_crashed(self):
        a, b, _ = self._identical_pair(self.tmp, data=b"same" * 128)
        ghost = str(self.tmp / "vanished_9.jpg")  # listed but gone before hashing
        with self.assertLogs("work5", level="WARNING") as logs:
            groups = work5.similarity_groups([str(a), str(b), ghost])
        self.assertEqual(len(groups), 1, "the vanished file is skipped, the pair survives")
        all_keys = {m["source_key"] for members in groups.values() for m in members}
        self.assertNotIn(ghost, all_keys, "the vanished file is absent from every group")
        # A source that vanished after discovery is incomplete scan input, not
        # an expected optional artifact: it must be diagnosed rather than
        # silently skipped (issue #183).
        self.assertEqual(len(logs.output), 1, "exactly one WARNING for the vanished source")
        self.assertIn(ghost, logs.output[0], "the WARNING names the source path")
        self.assertIn("stat", logs.output[0], "the WARNING names the failed operation")
        self.assertIn("FileNotFoundError", logs.output[0], "the WARNING names the exception")

    def test_stat_permission_error_warns_and_skips_source(self):
        # A source whose stat fails (e.g. image permissions) is skipped with a
        # WARNING naming the path, the operation and the exception, while the
        # readable duplicate pair still forms its group (issue #183). os.stat is
        # mocked so no real permission change is needed.
        a, b, _ = self._identical_pair(self.tmp, data=b"same" * 128)
        locked = self._write(self.tmp, "locked.jpg", b"locked-bytes")
        real_stat = os.stat

        def guarded_stat(path, *args, **kwargs):
            if str(path) == str(locked):
                raise PermissionError(13, "Permission denied")
            return real_stat(path, *args, **kwargs)

        with (
            mock.patch.object(work5.os, "stat", side_effect=guarded_stat),
            self.assertLogs("work5", level="WARNING") as logs,
        ):
            groups = work5.similarity_groups([str(a), str(b), str(locked)])

        self.assertEqual(len(logs.output), 1, "exactly one WARNING for the locked source")
        self.assertIn(str(locked), logs.output[0], "the WARNING names the source path")
        self.assertIn("stat", logs.output[0], "the WARNING names the failed operation")
        self.assertIn("PermissionError", logs.output[0], "the WARNING names the exception")
        self.assertEqual(len(groups), 1, "the readable duplicate pair survives")
        members = next(iter(groups.values()))
        self.assertEqual({m["source_key"] for m in members}, {str(a), str(b)})

    def test_hash_oserror_warns_and_skips_source(self):
        # A source whose hash/read fails is skipped with a WARNING naming the
        # path, the operation and the exception; the readable pair survives
        # (issue #183). hash_file is mocked so no real I/O error is needed.
        a, b, _ = self._identical_pair(self.tmp, data=b"same" * 128)
        broken = self._write(self.tmp, "broken.jpg", b"broken-bytes")
        real_hash = work5.hash_file

        def guarded_hash(path, *args, **kwargs):
            if str(path) == str(broken):
                raise OSError(5, "I/O error")
            return real_hash(path, *args, **kwargs)

        with (
            mock.patch.object(work5, "hash_file", side_effect=guarded_hash),
            self.assertLogs("work5", level="WARNING") as logs,
        ):
            groups = work5.similarity_groups([str(a), str(b), str(broken)])

        self.assertEqual(len(logs.output), 1, "exactly one WARNING for the broken source")
        self.assertIn(str(broken), logs.output[0], "the WARNING names the source path")
        self.assertIn("hash", logs.output[0], "the WARNING names the failed operation")
        self.assertIn("OSError", logs.output[0], "the WARNING names the exception")
        self.assertEqual(len(groups), 1, "the readable duplicate pair survives")
        members = next(iter(groups.values()))
        self.assertEqual({m["source_key"] for m in members}, {str(a), str(b)})

    def test_mixed_scan_warns_per_skipped_source_and_keeps_readable_groups(self):
        # A scan mixing readable and unreadable sources emits one WARNING per
        # skipped source (here a stat failure and a hash failure) and keeps the
        # readable duplicate group intact (issue #183).
        a, b, _ = self._identical_pair(self.tmp, data=b"same" * 128)
        locked = self._write(self.tmp, "locked.jpg", b"locked-bytes")
        unreadable = self._write(self.tmp, "unreadable.jpg", b"unreadable-bytes")
        real_stat = os.stat
        real_hash = work5.hash_file

        def guarded_stat(path, *args, **kwargs):
            if str(path) == str(locked):
                raise PermissionError(13, "Permission denied")
            return real_stat(path, *args, **kwargs)

        def guarded_hash(path, *args, **kwargs):
            if str(path) == str(unreadable):
                raise OSError(5, "I/O error")
            return real_hash(path, *args, **kwargs)

        with (
            mock.patch.object(work5.os, "stat", side_effect=guarded_stat),
            mock.patch.object(work5, "hash_file", side_effect=guarded_hash),
            self.assertLogs("work5", level="WARNING") as logs,
        ):
            groups = work5.similarity_groups([str(a), str(b), str(locked), str(unreadable)])

        self.assertEqual(len(logs.output), 2, "one WARNING per skipped source")
        joined = "\n".join(logs.output)
        self.assertIn(str(locked), joined, "the stat-failed source is named")
        self.assertIn("PermissionError", joined, "the stat exception is named")
        self.assertIn(str(unreadable), joined, "the hash-failed source is named")
        self.assertIn("OSError", joined, "the hash exception is named")
        self.assertEqual(len(groups), 1, "the readable duplicate pair survives")
        members = next(iter(groups.values()))
        self.assertEqual({m["source_key"] for m in members}, {str(a), str(b)})


class TestWriteResult(Work5TestCase):
    """``write_result`` writes one JSONL record per group, atomically."""

    def _groups(self, *members):
        digest = "d41d8cd98f00b204e9800998ecf8427e"
        return {digest: list(members)}, digest

    def test_one_record_per_group_with_full_schema(self):
        out = self.tmp / "duplicatefinder.jsonl"
        groups, digest = self._groups(
            {"source_key": "/src/a.jpg", "size_bytes": 10},
            {"source_key": "/src/b.jpg", "size_bytes": 10},
        )
        run_id = work5.write_result(out, groups, source_count=5)

        lines = out.read_text().splitlines()
        self.assertEqual(len(lines), 1, "exactly one record per group")
        rec = json.loads(lines[0])
        self.assertEqual(rec["run_id"], run_id)
        self.assertRegex(run_id, r"^[0-9a-f]{32}$", "run_id is a uuid4 hex digest")
        self.assertEqual(rec["algorithm"], "sha256")
        self.assertEqual(rec["sha256"], digest)
        self.assertEqual(rec["source_count"], 5)
        self.assertEqual(rec["duplicate_count"], 2)
        self.assertEqual(rec["sources"], groups[digest])
        # generated_at is a real, parseable UTC timestamp.
        datetime.fromisoformat(rec["generated_at"])

    def test_records_sorted_by_digest(self):
        out = self.tmp / "duplicatefinder.jsonl"
        groups = {
            "bbbb": [
                {"source_key": "/b1", "size_bytes": 2},
                {"source_key": "/b2", "size_bytes": 2},
            ],
            "aaaa": [
                {"source_key": "/a1", "size_bytes": 1},
                {"source_key": "/a2", "size_bytes": 1},
            ],
        }
        work5.write_result(out, groups, source_count=4)
        recs = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual([r["sha256"] for r in recs], ["aaaa", "bbbb"], "records are digest-sorted")
        self.assertEqual([r["duplicate_count"] for r in recs], [2, 2])

    def test_empty_groups_writes_an_empty_file(self):
        out = self.tmp / "duplicatefinder.jsonl"
        run_id = work5.write_result(out, {}, source_count=0)
        self.assertIsInstance(run_id, str)
        self.assertEqual(out.read_text(), "", "no groups means an empty artifact")

    def test_run_id_is_unique_per_call(self):
        out = self.tmp / "duplicatefinder.jsonl"
        groups = {
            "c0ffee": [{"source_key": "/a", "size_bytes": 1}, {"source_key": "/b", "size_bytes": 1}]
        }
        first = work5.write_result(out, groups, source_count=1)
        second = work5.write_result(out, groups, source_count=1)
        self.assertNotEqual(first, second, "each call mints a fresh run_id")
        self.assertEqual(json.loads(out.read_text().splitlines()[-1])["run_id"], second)

    def test_successful_write_leaves_no_stray_temp_file(self):
        out = self.tmp / "nested" / "duplicatefinder.jsonl"
        groups, _ = self._groups(
            {"source_key": "/a", "size_bytes": 1}, {"source_key": "/b", "size_bytes": 1}
        )
        work5.write_result(out, groups, source_count=1)
        siblings = [p.name for p in out.parent.iterdir()]
        self.assertEqual(
            siblings, ["duplicatefinder.jsonl"], "the temp file was replaced, not left behind"
        )

    def test_forced_error_cleans_up_the_temp_file(self):
        out = self.tmp / "duplicatefinder.jsonl"
        groups, _ = self._groups(
            {"source_key": "/a", "size_bytes": 1}, {"source_key": "/b", "size_bytes": 1}
        )
        parent = out.parent
        before = set(parent.iterdir())

        def boom(*_args, **_kwargs):
            raise OSError("forced atomic replace failure")

        with mock.patch.object(io_util.os, "replace", side_effect=boom), self.assertRaises(OSError):
            work5.write_result(out, groups, source_count=1)

        self.assertFalse(out.exists(), "a failed replace must not create the target")
        self.assertEqual(
            set(parent.iterdir()), before, "the half-written temp file was cleaned up on error"
        )


class TestMain(Work5TestCase):
    """``main`` wires the CLI to the pure pipeline without touching .workspace/."""

    def _run_main(self, argv):
        """Run main() with a patched environment and capture its stdout."""
        src = self.tmp / "src"
        src.mkdir()
        data = b"dup" * 1024
        self._write(src, "p1.jpg", data)
        self._write(src, "p2.jpg", data)  # a duplicate pair
        self._write(src, "solo.png", b"unique-only-bytes")
        env_dir = self.tmp / "env"
        env_dir.mkdir()
        fake_config = {
            "supported_images": ["jpg", "png"],
            "source_dir": [str(src)],
            "env_dir": env_dir,
        }
        captured = io.StringIO()
        with (
            mock.patch.object(
                work5.config_loader, "resolve_environment", return_value=("default", fake_config)
            ) as resolved,
            mock.patch.object(sys, "argv", argv),
            redirect_stdout(captured),
        ):
            work5.main()
        return resolved, captured.getvalue()

    def test_flags_select_source_and_output(self):
        out = self.tmp / "out" / "duplicatefinder.jsonl"
        resolved, summary = self._run_main(
            ["work5.py", "--screenshot-dir", str(self.tmp / "src"), "--output", str(out)]
        )
        # The -env flag was omitted, so the default environment is consulted.
        resolved.assert_called_once_with(config_loader.DEFAULT_ENV)
        self.assertTrue(out.is_file(), "the artifact was written to the --output path")
        records = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["duplicate_count"], 2)
        self.assertEqual(records[0]["source_count"], 3)
        match = re.search(r"Duplicate scan ([0-9a-f]{32}):", summary)
        self.assertIsNotNone(match, "the summary carries the 32-char uuid4 run_id")
        self.assertIn("3 picture(s)", summary)
        self.assertIn("1 duplicate group(s)", summary)
        self.assertIn(str(out), summary)

    def test_config_defaults_for_source_and_output(self):
        # No --screenshot-dir and no --output: main falls back to config["source_dir"]
        # and config["env_dir"], exercising the argparse defaults.
        env_dir = self.tmp / "env"
        expected = env_dir / "duplicatefinder.jsonl"
        resolved, summary = self._run_main(["work5.py"])
        self.assertTrue(expected.is_file(), "the artifact is written under the config env_dir")
        records = [json.loads(line) for line in expected.read_text().splitlines() if line.strip()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["duplicate_count"], 2)
        self.assertIn(str(expected), summary)

    def test_main_arms_shared_timestamp_level_log_format(self):
        # The CLI must configure the shared timestamp+level log format so a
        # source skipped for an I/O failure lands on stderr as a WARNING instead
        # of hiding inside the stdout summary (issue #183). ``basicConfig`` is
        # mocked here so verifying the setup never reconfigures the process-wide
        # root logger for the rest of the suite, and the stdout summary is kept.
        src = self.tmp / "src"
        src.mkdir()
        self._write(src, "p1.jpg", b"dup" * 1024)
        self._write(src, "p2.jpg", b"dup" * 1024)  # a duplicate pair
        env_dir = self.tmp / "env"
        env_dir.mkdir()
        fake_config = {
            "supported_images": ["jpg"],
            "source_dir": [str(src)],
            "env_dir": env_dir,
        }
        captured = io.StringIO()
        with (
            mock.patch.object(
                work5.config_loader, "resolve_environment", return_value=("default", fake_config)
            ),
            mock.patch.object(sys, "argv", ["work5.py"]),
            mock.patch.object(logging, "basicConfig") as basic_config,
            redirect_stdout(captured),
        ):
            work5.main()
        basic_config.assert_called_once_with(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
        )
        # The successful summary stays on stdout alongside the logging setup.
        self.assertIn("Duplicate scan", captured.getvalue())
        self.assertIn("2 picture(s)", captured.getvalue())


if __name__ == "__main__":
    unittest.main()

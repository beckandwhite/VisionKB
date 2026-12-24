"""End-to-end integration test for the picture pipeline (issue #14).

Runs one synthetic image through the real pipeline entry point (`backend.run`)
with the workspace redirected to a temp dir, then asserts the two artifacts the
run must produce: a `work1_generic.jsonl` record for the fixture and a generated
thumbnail. The test is *skipped* (never failed) when Ollama is unreachable, so it
is a no-op on machines or CI jobs without Ollama -- e.g. the plain `unittest`
smoke job.

The record check is a real-inference check (issue #172): the fixture's record
must carry a dict `output` with no `error` key and a nonempty string `answer`,
and the pipeline is pinned to the same Ollama base URL the skip probe checks --
a green run can therefore never conceal a failed model call. The hermetic
`unittest` regressions at the bottom of this module pin those assertions
without Ollama, pytest, Pillow or any model package.
"""

import argparse
import json
import os
import shutil
import sys
import unittest
import urllib.request
from pathlib import Path

# pytest is only installed in the integration job; the plain `unittest` smoke job
# does not have it, so guard the import to keep this module importable there too.
try:
    import pytest
except ModuleNotFoundError:
    pytest = None

# Repo root (the parent of this tests/ dir) so `backend` / `config_loader` import
# from whatever directory pytest happens to run from.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Fallback base URL when the environment does not override it. Deliberately the
# localhost default and never the template's machine-specific `ollama_base`
# host, which does not resolve wherever the test runs off its origin machine
# (issue #172).
DEFAULT_OLLAMA_BASE = "http://localhost:11434"


def ollama_base_url():
    """Return the Ollama base URL shared by the skip probe and the pipeline run.

    ``OLLAMA_BASE_URL`` wins when set to a non-empty value; otherwise the
    localhost default applies. The integration test injects this same value
    into the pipeline configuration, so the probe can never vouch for a
    different endpoint than the one inference actually uses (issue #172).
    """
    return os.environ.get("OLLAMA_BASE_URL") or DEFAULT_OLLAMA_BASE


def ollama_available():
    """Return True if an Ollama HTTP endpoint answers on the configured base URL."""
    try:
        urllib.request.urlopen(ollama_base_url() + "/api/tags", timeout=2)
        return True
    except Exception:
        return False


def _needs_ollama(func):
    """Skip `func` when Ollama is unreachable.

    Under pytest this registers a real skip mark; under `unittest` (which has no
    module-level skip here) it is a no-op because `unittest` never collects
    standalone functions, so the module still imports cleanly.
    """
    if pytest is not None:
        return pytest.mark.skipif(not ollama_available(), reason="Ollama not reachable")(func)
    return func


def _assert_successful_work1_record(records, source_key):
    """Assert the work1 record for *source_key* reports a successful inference.

    The matching record must exist, carry a dict ``output`` without an ``error``
    key and a nonempty string ``answer``. Anything else -- above all the
    ``{"error": ...}`` envelope a failed Ollama call produces -- fails with the
    returned error as context, so a passing integration run can never conceal
    broken model/endpoint configuration (issue #172).
    """
    record = next(
        (rec for rec in records if isinstance(rec, dict) and rec.get("source_key") == source_key),
        None,
    )
    assert record is not None, (
        f"no work1 record with exact source_key {source_key!r}; checked {len(records)} record(s)"
    )
    output = record.get("output")
    assert isinstance(output, dict), f"work1 output is not a dict: {output!r}"
    assert "error" not in output, f"work1 inference failed for {source_key!r}: {output['error']!r}"
    answer = output.get("answer")
    assert isinstance(answer, str), f"work1 answer is not a string: {answer!r}"
    assert answer != "", f"work1 answer for {source_key!r} is empty"


@_needs_ollama
def test_pipeline_produces_work1_record_and_thumbnail(tmp_path, monkeypatch):
    """One image through backend.run must yield a work1 record and a thumbnail."""
    import backend
    import config_loader
    import tracker

    # Pin the pipeline to the very base URL the skip probe just checked, so a
    # reachable probe can never mask an unreachable pipeline host (the template
    # ships a machine-specific one). Scoped: monkeypatch undoes it at test end.
    monkeypatch.setenv("OLLAMA_BASE_URL", ollama_base_url())

    sources = tmp_path / "images"
    sources.mkdir()
    workspace = tmp_path / "workspace"
    fixture = sources / "fixture.jpg"
    # Copy the committed synthetic fixture into a throwaway source dir.
    shutil.copy(REPO_ROOT / "tests" / "fixtures" / "fixture.jpg", fixture)

    # Redirect the pipeline's workspace into tmp so the run never touches ./.workspace.
    old_workspace, old_root = config_loader.WORKSPACE_DIR, config_loader.ROOT_CONFIG_PATH
    config_loader.WORKSPACE_DIR = workspace
    config_loader.ROOT_CONFIG_PATH = workspace / "config.json"
    try:
        args = argparse.Namespace(
            env="itest",
            screenshot_dir=str(sources),
            count=None,
            until=None,
            wait=True,
        )
        backend.run(args)
    finally:
        config_loader.WORKSPACE_DIR = old_workspace
        config_loader.ROOT_CONFIG_PATH = old_root

    env_dir = workspace / "itest"
    result_file = env_dir / "work1_generic.jsonl"
    assert result_file.is_file(), "work1_generic.jsonl was not written"
    records = [
        json.loads(line)
        for line in result_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # The tracker keys sources by their absolute path; match that exact key
    # instead of a filename suffix, which any *fixture.jpg would satisfy.
    _assert_successful_work1_record(records, tracker.file_key(str(fixture)))

    thumb = env_dir / "thumbnails" / "fixture.jpg"
    assert thumb.is_file(), "thumbnail was not generated"
    assert thumb.stat().st_size > 0, "thumbnail is empty"


# --------------------------------------------------------------------------- #
# Hermetic regressions for _assert_successful_work1_record (issue #172): plain
# unittest, no Ollama/pytest/Pillow/model packages, and they pin the observed
# false positive -- an error-envelope record must never be accepted.
# --------------------------------------------------------------------------- #
class Work1RecordAssertionTestCase(unittest.TestCase):
    """Regression coverage for the integration test's record assertions."""

    SOURCE_KEY = "/images/fixture.jpg"

    def _record(self, output, source_key=SOURCE_KEY):
        """Build one work1 envelope; *source_key* defaults to the fixture's."""
        return {"source_key": source_key, "output": output}

    def test_valid_answer_is_accepted(self):
        records = [self._record({"answer": "A cat sleeping on a red mat."})]
        _assert_successful_work1_record(records, self.SOURCE_KEY)

    def test_error_only_output_is_rejected(self):
        # The exact envelope observed in the false positive (issue #172): the
        # helper must reject it and surface the returned error as context.
        envelope = self._record(
            {
                "error": (
                    "Ollama /api/generate failed: <urlopen error [Errno 8] "
                    "nodename nor servname provided, or not known>"
                )
            }
        )
        with self.assertRaises(AssertionError) as ctx:
            _assert_successful_work1_record([envelope], self.SOURCE_KEY)
        self.assertIn("Ollama /api/generate failed", str(ctx.exception))

    def test_wrong_source_key_is_rejected(self):
        # The old suffix check would have accepted this record.
        other = self._record({"answer": "ok"}, source_key="/elsewhere/fixture.jpg")
        with self.assertRaises(AssertionError):
            _assert_successful_work1_record([other], self.SOURCE_KEY)

    def test_record_without_source_key_is_rejected(self):
        with self.assertRaises(AssertionError):
            _assert_successful_work1_record([{"output": {"answer": "ok"}}], self.SOURCE_KEY)

    def test_missing_answer_is_rejected(self):
        with self.assertRaises(AssertionError):
            _assert_successful_work1_record([self._record({})], self.SOURCE_KEY)

    def test_empty_answer_is_rejected(self):
        with self.assertRaises(AssertionError):
            _assert_successful_work1_record([self._record({"answer": ""})], self.SOURCE_KEY)

    def test_non_string_answer_is_rejected(self):
        with self.assertRaises(AssertionError):
            _assert_successful_work1_record([self._record({"answer": 42})], self.SOURCE_KEY)

    def test_malformed_output_is_rejected(self):
        for output in ("A cat.", ["a", "b"], None):
            with self.subTest(output=output), self.assertRaises(AssertionError):
                _assert_successful_work1_record([self._record(output)], self.SOURCE_KEY)
        # A record with no output key at all is malformed the same way.
        with self.assertRaises(AssertionError):
            _assert_successful_work1_record([{"source_key": self.SOURCE_KEY}], self.SOURCE_KEY)

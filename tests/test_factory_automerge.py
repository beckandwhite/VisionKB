"""Regression tests for the factory auto-merge gate (issue #190).

These tests execute the REAL ``scripts/factory-automerge.sh`` against a fake
``gh`` executable that serves fixture JSON files named after the endpoint it
is asked for, so no GitHub call can ever leave the process. The fake ``gh``
records every invocation to a log file; assertions inspect both the recorded
merge commands (which must carry ``--match-head-commit`` with the verified
head) and the absence of merges whenever CI, Security or CodeQL has not
completed successfully for the pull request's current head SHA.

Covered gate cases:
  * all three workflows succeed -> merge, in both native-auto and
    immediate-merge modes, from every supported trigger event;
  * a failed / cancelled / skipped / timed-out / queued / in-progress run,
    a missing run, a newer rerun superseding an older success and a stale
    head all block the merge;
  * GitHub API errors fail closed (no merge, non-zero exit);
  * drafts, unlabelled, closed and already-auto-merged PRs are untouched;
  * workflow_run events only reconcile PRs whose head matches the event.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "factory-automerge.sh"

REPO = "acme/factory"
HEAD = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
STALE_HEAD = "b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3"
OTHER_HEAD = "c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"
WORKFLOWS = ("ci.yml", "security.yml", "codeql.yml")

# The fake gh: records every invocation, serves fixture files named after the
# requested endpoint, and simulates API errors for missing fixtures. The
# fixture-name mangling below must stay in sync with _fixture_name().
FAKE_GH = """#!/usr/bin/env bash
# Fake gh for tests/test_factory_automerge.py -- never talk to GitHub.
set -u
dir="${FAKE_GH_FIXTURE_DIR:?FAKE_GH_FIXTURE_DIR not set}"
log="${FAKE_GH_LOG:?FAKE_GH_LOG not set}"
printf '%s\\n' "$*" >>"$log"
cmd="${1:-}"
if [ "$cmd" != "api" ]; then
  exit "${FAKE_GH_MERGE_EXIT:-0}"
fi
endpoint="${2:-}"
name=$(printf '%s' "$endpoint" | sed -e 's|/|_|g' -e 's|?|_q_|g' -e 's|&|_a_|g' -e 's|=|_e_|g')
fixture="$dir/$name.json"
if [ ! -f "$fixture" ]; then
  echo "fake-gh: no fixture for endpoint: $endpoint" >&2
  exit 1
fi
cat "$fixture"
"""


def _fixture_name(endpoint):
    """Mangle an endpoint into its fixture file name (mirrors FAKE_GH)."""
    return (
        endpoint.replace("/", "_").replace("?", "_q_").replace("&", "_a_").replace("=", "_e_")
        + ".json"
    )


def _run(run_number, status="completed", conclusion="success", **extra):
    """One GitHub Actions workflow run object."""
    run = {"run_number": run_number, "status": status}
    if conclusion is not None:
        run["conclusion"] = conclusion
    run.update(extra)
    return run


def _pr(number, head_sha, state="open", draft=False, labels=("autonomous-pr",), auto_merge=None):
    """One GitHub pull request object as returned by ``pulls/{number}``."""
    pr = {
        "number": number,
        "state": state,
        "draft": draft,
        "labels": [{"name": name} for name in labels],
        "head": {"sha": head_sha},
    }
    if auto_merge is not None:
        pr["auto_merge"] = auto_merge
    return pr


def _workflow_run_event(workflow_name, head_sha):
    return {"workflow_run": {"name": workflow_name, "head_sha": head_sha, "event": "completed"}}


def _pull_request_event(number):
    return {"pull_request": {"number": number}}


class FactoryAutomergeGateTestCase(unittest.TestCase):
    """Base with an isolated fixture/bin/log sandbox and gate helpers."""

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="factory-automerge-"))
        self.addCleanup(shutil.rmtree, str(self._tmp), ignore_errors=True)
        self._reset_sandbox()

    def _reset_sandbox(self):
        """Rebuild the fake-gh bin dir, fixtures dir and call log."""
        for name in ("fixtures", "bin"):
            path = self._tmp / name
            if path.exists():
                shutil.rmtree(str(path))
            path.mkdir()
        self.fixtures = self._tmp / "fixtures"
        self.bin = self._tmp / "bin"
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.log = self._tmp / "gh.log"
        if self.log.exists():
            self.log.unlink()

    # -- fixture writers ----------------------------------------------------
    def _write_fixture(self, endpoint, body):
        (self.fixtures / _fixture_name(endpoint)).write_text(json.dumps(body))

    def add_open_pulls(self, *pulls):
        self._write_fixture(f"repos/{REPO}/pulls?state=open&per_page=100", list(pulls))

    def add_pr(self, pr):
        self._write_fixture(f"repos/{REPO}/pulls/{pr['number']}", pr)

    def add_runs(self, workflow, head_sha, runs):
        endpoint = (
            f"repos/{REPO}/actions/workflows/{workflow}/runs"
            f"?head_sha={head_sha}&event=pull_request&per_page=20"
        )
        self._write_fixture(endpoint, {"workflow_runs": runs})

    def add_all_success_runs(self, head_sha):
        for workflow in WORKFLOWS:
            self.add_runs(workflow, head_sha, [_run(1)])

    def add_repo(self, allow_auto_merge):
        self._write_fixture(f"repos/{REPO}", {"allow_auto_merge": allow_auto_merge})

    # -- runner and assertions ----------------------------------------------
    def run_gate(self, event, event_name, merge_exit=None):
        event_path = self._tmp / "event.json"
        event_path.write_text(json.dumps(event))
        env = {
            "PATH": os.pathsep.join([str(self.bin), os.environ.get("PATH", "")]),
            "GH_REPO": REPO,
            "GITHUB_EVENT_NAME": event_name,
            "GITHUB_EVENT_PATH": str(event_path),
            "FAKE_GH_FIXTURE_DIR": str(self.fixtures),
            "FAKE_GH_LOG": str(self.log),
        }
        if merge_exit is not None:
            env["FAKE_GH_MERGE_EXIT"] = str(merge_exit)
        return subprocess.run(
            ["bash", str(GATE_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def gh_calls(self):
        if not self.log.exists():
            return []
        return self.log.read_text().splitlines()

    def merge_calls(self):
        return [line for line in self.gh_calls() if line.startswith("pr merge")]

    def workflow_calls(self):
        return [line for line in self.gh_calls() if "/actions/workflows/" in line]


class TestAllSuccessMerges(FactoryAutomergeGateTestCase):
    """An eligible PR merges only when all three workflows passed."""

    def test_each_trigger_event_merges_when_all_three_succeed(self):
        triggers = [
            ("workflow_run CI", _workflow_run_event("CI", HEAD), "workflow_run"),
            ("workflow_run Security", _workflow_run_event("Security", HEAD), "workflow_run"),
            ("workflow_run CodeQL", _workflow_run_event("CodeQL", HEAD), "workflow_run"),
            ("pull_request_target labeled", _pull_request_event(7), "pull_request_target"),
            ("pull_request_review submitted", _pull_request_event(7), "pull_request_review"),
        ]
        for label, event, event_name in triggers:
            with self.subTest(trigger=label):
                self._reset_sandbox()
                self.add_open_pulls(_pr(7, HEAD))
                self.add_pr(_pr(7, HEAD))
                self.add_all_success_runs(HEAD)
                self.add_repo(True)
                result = self.run_gate(event, event_name)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    self.merge_calls(),
                    [f"pr merge 7 --auto --squash --delete-branch --match-head-commit {HEAD}"],
                )

    def test_immediate_merge_mode_pins_head_commit(self):
        self.add_open_pulls(_pr(7, HEAD))
        self.add_pr(_pr(7, HEAD))
        self.add_all_success_runs(HEAD)
        self.add_repo(False)
        result = self.run_gate(_workflow_run_event("CI", HEAD), "workflow_run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.merge_calls(),
            [f"pr merge 7 --squash --delete-branch --match-head-commit {HEAD}"],
        )

    def test_merge_command_failure_is_reported(self):
        self.add_open_pulls(_pr(7, HEAD))
        self.add_pr(_pr(7, HEAD))
        self.add_all_success_runs(HEAD)
        self.add_repo(False)
        result = self.run_gate(_workflow_run_event("CI", HEAD), "workflow_run", merge_exit=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            self.merge_calls(),
            [f"pr merge 7 --squash --delete-branch --match-head-commit {HEAD}"],
        )


class TestBlockingCheckStates(FactoryAutomergeGateTestCase):
    """Any non-success latest run of a required workflow blocks the merge."""

    def test_non_success_conclusion_blocks_merge(self):
        blocking = [
            ("security.yml", "failure"),
            ("security.yml", "cancelled"),
            ("security.yml", "skipped"),
            ("security.yml", "timed_out"),
            ("codeql.yml", "failure"),
            ("codeql.yml", "cancelled"),
            ("ci.yml", "failure"),
        ]
        for workflow, conclusion in blocking:
            with self.subTest(workflow=workflow, conclusion=conclusion):
                self._reset_sandbox()
                self.add_open_pulls(_pr(7, HEAD))
                self.add_pr(_pr(7, HEAD))
                self.add_all_success_runs(HEAD)
                self.add_runs(workflow, HEAD, [_run(1, conclusion=conclusion)])
                self.add_repo(True)
                result = self.run_gate(_workflow_run_event("Security", HEAD), "workflow_run")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.merge_calls(), [])

    def test_missing_run_blocks_merge(self):
        for missing in WORKFLOWS:
            with self.subTest(missing=missing):
                self._reset_sandbox()
                self.add_open_pulls(_pr(7, HEAD))
                self.add_pr(_pr(7, HEAD))
                self.add_all_success_runs(HEAD)
                self.add_runs(missing, HEAD, [])
                self.add_repo(True)
                result = self.run_gate(_workflow_run_event("Security", HEAD), "workflow_run")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.merge_calls(), [])

    def test_newer_rerun_overrides_older_success(self):
        reruns = [
            ("queued", _run(6, status="queued", conclusion=None)),
            ("in_progress", _run(6, status="in_progress", conclusion=None)),
            ("failed", _run(6, conclusion="failure")),
        ]
        for label, latest in reruns:
            for order, runs in (
                ("oldest-first", [_run(5), latest]),
                ("newest-first", [latest, _run(5)]),
            ):
                with self.subTest(rerun=label, order=order):
                    self._reset_sandbox()
                    self.add_open_pulls(_pr(7, HEAD))
                    self.add_pr(_pr(7, HEAD))
                    self.add_all_success_runs(HEAD)
                    self.add_runs("security.yml", HEAD, runs)
                    self.add_repo(True)
                    result = self.run_gate(_workflow_run_event("Security", HEAD), "workflow_run")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.merge_calls(), [])

    def test_stale_head_blocks_merge(self):
        # The three workflows succeeded for an older head; the PR has since
        # moved on and nothing has run for the current head yet.
        self.add_open_pulls(_pr(7, HEAD))
        self.add_pr(_pr(7, HEAD))
        self.add_all_success_runs(STALE_HEAD)
        for workflow in WORKFLOWS:
            self.add_runs(workflow, HEAD, [])
        self.add_repo(True)
        result = self.run_gate(_workflow_run_event("Security", HEAD), "workflow_run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.merge_calls(), [])


class TestApiErrorsFailClosed(FactoryAutomergeGateTestCase):
    """A GitHub API error must never produce a merge."""

    def test_open_pull_list_error(self):
        result = self.run_gate(_workflow_run_event("CI", HEAD), "workflow_run")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.merge_calls(), [])

    def test_pr_fetch_error(self):
        self.add_open_pulls(_pr(7, HEAD))
        result = self.run_gate(_pull_request_event(7), "pull_request_target")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.merge_calls(), [])

    def test_workflow_runs_fetch_error(self):
        self.add_open_pulls(_pr(7, HEAD))
        self.add_pr(_pr(7, HEAD))
        self.add_runs("ci.yml", HEAD, [_run(1)])
        self.add_runs("security.yml", HEAD, [_run(1)])
        # The codeql.yml runs fixture is deliberately missing -> API error.
        self.add_repo(True)
        result = self.run_gate(_workflow_run_event("CI", HEAD), "workflow_run")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.merge_calls(), [])

    def test_repo_settings_error(self):
        self.add_open_pulls(_pr(7, HEAD))
        self.add_pr(_pr(7, HEAD))
        self.add_all_success_runs(HEAD)
        # All gates pass but the repository settings call has no fixture.
        result = self.run_gate(_workflow_run_event("CI", HEAD), "workflow_run")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.merge_calls(), [])

    def test_invalid_head_sha_blocks(self):
        self.add_pr(_pr(7, "not-a-sha"))
        result = self.run_gate(_pull_request_event(7), "pull_request_target")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.merge_calls(), [])


class TestIneligiblePrsUntouched(FactoryAutomergeGateTestCase):
    """Drafts, unlabelled, closed and already-auto-merged PRs are left alone."""

    def test_draft_pr_is_untouched(self):
        self.add_open_pulls(_pr(7, HEAD, draft=True))
        self.add_pr(_pr(7, HEAD, draft=True))
        self.add_all_success_runs(HEAD)
        self.add_repo(True)
        result = self.run_gate(_workflow_run_event("CI", HEAD), "workflow_run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.merge_calls(), [])
        self.assertEqual(self.workflow_calls(), [])

    def test_unlabelled_pr_is_untouched(self):
        self.add_open_pulls(_pr(7, HEAD, labels=("bug",)))
        self.add_pr(_pr(7, HEAD, labels=("bug",)))
        self.add_all_success_runs(HEAD)
        self.add_repo(True)
        result = self.run_gate(_pull_request_event(7), "pull_request_target")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.merge_calls(), [])
        self.assertEqual(self.workflow_calls(), [])

    def test_closed_pr_is_untouched(self):
        self.add_pr(_pr(7, HEAD, state="closed"))
        self.add_all_success_runs(HEAD)
        result = self.run_gate(_pull_request_event(7), "pull_request_review")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_pr_with_existing_auto_merge_is_skipped(self):
        self.add_pr(_pr(7, HEAD, auto_merge={"node_id": "AC_org"}))
        self.add_all_success_runs(HEAD)
        result = self.run_gate(_pull_request_event(7), "pull_request_target")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.merge_calls(), [])
        self.assertEqual(self.workflow_calls(), [])

    def test_no_candidate_prs_is_a_noop(self):
        self.add_open_pulls()
        result = self.run_gate(_workflow_run_event("CI", HEAD), "workflow_run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.merge_calls(), [])


class TestWorkflowRunHeadFilter(FactoryAutomergeGateTestCase):
    """workflow_run events only reconcile PRs whose head matches."""

    def test_other_head_prs_are_not_reconciled(self):
        self.add_open_pulls(_pr(7, HEAD), _pr(8, OTHER_HEAD))
        self.add_pr(_pr(7, HEAD))
        self.add_pr(_pr(8, OTHER_HEAD))
        self.add_all_success_runs(HEAD)
        self.add_runs("security.yml", HEAD, [_run(1, conclusion="failure")])
        result = self.run_gate(_workflow_run_event("Security", HEAD), "workflow_run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.merge_calls(), [])
        fetched = [line for line in self.gh_calls() if "pulls/8" in line]
        self.assertEqual(fetched, [])


if __name__ == "__main__":
    unittest.main()

"""Structural regression tying the pip-audit job to the backend image (issue #188).

Dockerfile.backend installs the hashed ``requirements.lock`` on Python 3.14, so
the dependency audit must check *that* dependency set under *that* interpreter.
Auditing the floating ``requirements.txt`` on a different Python can go green
once an upstream publishes a fixed release while the shipped locked set stays
vulnerable, and it never validates the shipped interpreter's dependency
resolution (issue #188, child of audit #186).

These are deliberately narrow, stdlib-only text assertions against the quoted-on
workflow file -- no third-party YAML parser, nothing extra to install (the CI
jobs that run this suite only install the dev/pytest tooling). They fail if the
job is changed back to the floating manifest, moved to a Python version that
mismatches Dockerfile.backend, collapsed into a single combined pip-audit
invocation (pip's automatic --require-hashes mode rejects the hashed lock plus
the unhashed dev manifest together), or given advisory suppression
(``--ignore-vuln``, ``continue-on-error``, ``|| true``). Any legitimate change
to the audit command or interpreter must update this test in the same PR.
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "security.yml"
BACKEND_DOCKERFILE_PATH = REPO_ROOT / "Dockerfile.backend"

# A top-level job key at the workflow's 2-space indent, e.g. "  pip-audit:".
_JOB_KEY_RE = re.compile(r"^  [A-Za-z0-9_-]+:\s*$")

# The two audit invocations: the locked runtime manifest, then the dev
# manifest. They must stay separate commands: pip-audit feeds every -r file
# into one pip resolution, and pip turns on --require-hashes automatically
# when any requirement is hashed -- the hashed lock and the unhashed dev
# manifest cannot share a single invocation (issue #188).
_LOCK_AUDIT_RE = re.compile(r"(?m)^\s*run:\s*pip-audit\s+-r\s+requirements\.lock\s*$")
_DEV_AUDIT_RE = re.compile(r"(?m)^\s*run:\s*pip-audit\s+-r\s+requirements-dev\.txt\s*$")

# The floating manifest as an audit input. "requirements-dev.txt" does not
# contain the substring "requirements.txt", so this only matches the floating
# file being passed to pip-audit.
_FLOATING_INPUT_RE = re.compile(r"-r\s+requirements\.txt\b")

# A setup-python version line, e.g. python-version: "3.14".
_PYTHON_VERSION_RE = re.compile(r'(?m)^\s*python-version:\s*"?([0-9.]+)"?\s*$')

# The backend image's interpreter and the manifest it installs.
_IMAGE_PYTHON_RE = re.compile(r"(?m)^FROM\s+python:([0-9.]+)-slim\s*$")
_IMAGE_LOCK_INSTALL_RE = re.compile(
    r"(?m)^RUN\s+pip\s+install\s+--no-cache-dir\s+-r\s+requirements\.lock\s*$"
)


def _job_block(job_name):
    """Return the text of the named top-level job in security.yml.

    The block starts at the job's header line (``  <job_name>:``) and ends at
    the next top-level job header or EOF; comments preceding the job are not
    part of it. Raises AssertionError if the job is missing.
    """
    lines = WORKFLOW_PATH.read_text(encoding="utf-8").splitlines()
    header = f"  {job_name}:"
    if header not in lines:
        raise AssertionError(f"job {job_name!r} not found in {WORKFLOW_PATH.name}")
    start = lines.index(header)
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if _JOB_KEY_RE.match(lines[i]):
            end = i
            break
    return "\n".join(lines[start:end])


class DependencyAuditConfigTests(unittest.TestCase):
    def setUp(self):
        self.job = _job_block("pip-audit")

    def test_audit_command_uses_locked_runtime_manifest(self):
        """Runtime audit input is the shipped lockfile, never floating requirements.txt."""
        self.assertRegex(self.job, _LOCK_AUDIT_RE)
        self.assertRegex(self.job, _DEV_AUDIT_RE)
        self.assertNotRegex(self.job, _FLOATING_INPUT_RE)

    def test_audit_interpreter_matches_backend_image(self):
        """The pip-audit job runs on the same Python as Dockerfile.backend."""
        dockerfile = BACKEND_DOCKERFILE_PATH.read_text(encoding="utf-8")
        image_match = _IMAGE_PYTHON_RE.search(dockerfile)
        self.assertIsNotNone(
            image_match, "Dockerfile.backend: no 'FROM python:<version>-slim' line"
        )
        job_match = _PYTHON_VERSION_RE.search(self.job)
        self.assertIsNotNone(job_match, "pip-audit job: no python-version line")
        self.assertEqual(
            job_match.group(1),
            image_match.group(1),
            "pip-audit interpreter must match the backend image interpreter",
        )

    def test_backend_image_installs_the_audited_lockfile(self):
        """The audited runtime manifest is the one the backend image installs."""
        dockerfile = BACKEND_DOCKERFILE_PATH.read_text(encoding="utf-8")
        self.assertRegex(dockerfile, _IMAGE_LOCK_INSTALL_RE)

    def test_audit_policy_has_no_suppression(self):
        """pip-audit stays pinned and fails on any advisory, with no suppression."""
        self.assertRegex(self.job, r"(?m)^\s*run:\s*pip\s+install\s+'pip-audit==2\.10\.1'\s*$")
        self.assertNotIn("--ignore", self.job)
        self.assertNotIn("continue-on-error", self.job)
        self.assertNotRegex(self.job, r"\|\|")


if __name__ == "__main__":
    unittest.main()

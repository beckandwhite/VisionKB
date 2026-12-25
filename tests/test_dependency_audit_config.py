"""Regression tests for the backend dependency audit configuration."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DependencyAuditConfigTests(unittest.TestCase):
    def setUp(self):
        workflow = (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
        match = re.search(r"(?ms)^  pip-audit:\n(.*?)(?=^  [\w-]+:|\Z)", workflow)
        self.assertIsNotNone(match, "pip-audit job not found")
        self.job = match.group(1)
        self.dockerfile = (ROOT / "Dockerfile.backend").read_text(encoding="utf-8")

    def test_interpreter_matches_backend(self):
        image = re.search(r"(?m)^FROM python:([0-9.]+)-slim$", self.dockerfile)
        version = re.search(r'(?m)^[ \t]*python-version: "([0-9.]+)"$', self.job)
        self.assertIsNotNone(image)
        self.assertIsNotNone(version)
        self.assertEqual(version.group(1), image.group(1))

    def test_audits_the_installed_lock_and_dev_manifest_separately(self):
        self.assertRegex(
            self.dockerfile, r"(?m)^RUN pip install --no-cache-dir -r requirements\.lock$"
        )
        self.assertRegex(self.job, r"(?m)^[ \t]*run: pip-audit -r requirements\.lock$")
        self.assertRegex(self.job, r"(?m)^[ \t]*run: pip-audit -r requirements-dev\.txt$")
        self.assertNotRegex(self.job, r"-r[ \t]+requirements\.txt\b")

    def test_dev_audit_runs_after_runtime_advisories(self):
        self.assertRegex(
            self.job,
            r"(?m)^      - name: audit locked runtime dependencies\n"
            r"        id: runtime_audit\n"
            r"        run: pip-audit -r requirements\.lock\n"
            r"      - name: audit dev tooling dependencies\n"
            r"        if: \$\{\{ !cancelled\(\) && steps\.runtime_audit\.outcome "
            r"!= 'skipped' \}\}\n"
            r"        run: pip-audit -r requirements-dev\.txt$",
        )

    def test_audit_policy_is_unchanged(self):
        self.assertRegex(self.job, r"(?m)^[ \t]*run: pip install 'pip-audit==2\.10\.1'$")
        self.assertNotIn("--ignore", self.job)
        self.assertNotIn("continue-on-error", self.job)
        self.assertNotIn("||", self.job)


if __name__ == "__main__":
    unittest.main()

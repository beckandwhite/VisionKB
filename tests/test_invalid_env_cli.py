"""An invalid ``-env`` name must fail cleanly on every env-taking CLI.

``config_loader.validate_env_name`` (issue #121) rejects names such as ``..``
with a ``ValueError``. The entry points must turn that into a one-line error
and a non-zero exit, not a Python traceback.
"""

import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

CASES = [
    ("work5.py", ["-env", ".."]),
    ("work6.py", ["-env", ".."]),
    ("work7.py", ["build", "-env", ".."]),
    ("backend.py", ["-env", ".."]),
    ("frontend.py", ["-env", "/x"]),
]


class TestInvalidEnvCli(unittest.TestCase):
    def test_invalid_env_is_a_clean_error(self):
        for script, argv in CASES:
            with self.subTest(script=script):
                proc = subprocess.run(
                    [sys.executable, str(REPO_ROOT / script), *argv],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    cwd=REPO_ROOT,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertTrue(proc.stderr.strip(), "expected a diagnostic on stderr")


if __name__ == "__main__":
    unittest.main()

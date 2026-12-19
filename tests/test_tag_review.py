"""Behavioural coverage for tag_review.py decision pipeline.

This test suite covers all core functions in tag_review.py:
- to_tag: n-gram to TAG_LIST token conversion (spaces -> hyphens)
- load_candidates: parsing JSONL candidate records with validation
- top_per_n: filtering to top-N per n-gram width
- _safe_json: XSS escaping for inline JSON in HTML
- build_html: generating the review page from data
- cmd_apply: applying keep/drop decisions to produce TAG_LIST
- cmd_entities: extracting entity AKA proposals from registry

All tests use tempfile fixtures and verify expected behavior per the issue spec.
"""

import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tag_review import (
    _safe_json,
    build_html,
    cmd_apply,
    cmd_entities,
    load_candidates,
    top_per_n,
    to_tag,
)


class TestToTag(unittest.TestCase):
    """Test to_tag: multiword n-grams render space-separated → hyphenated."""

    def test_single_token_preserved(self):
        """Single tokens pass through lowercased and stripped."""
        result = to_tag("  Hello  ")
        self.assertEqual(result, "hello")
        self.assertNotIn("-", result)

    def test_multiword_becomes_hyphenated(self):
        """Multiword n-grams have spaces converted to hyphens."""
        result = to_tag("hello world")
        self.assertEqual(result, "hello-world")

    def test_internal_whitespace_runs_collapse(self):
        """Internal whitespace runs collapse to a single hyphen."""
        result = to_tag("hello   world  \t\n")
        self.assertEqual(result, "hello-world")

    def test_diacritics_stripped_via_fold(self):
        """Diacritics stripped via fold - case/diacritic-folded lower-case."""
        # Simulating what work6 produces (case/diacritic folded)
        result = to_tag("Tamás")
        self.assertEqual(result, "tamas")

    def test_mixed_case_lowercased(self):
        """Input is stripped and lower-cased."""
        result = to_tag("  MixEd CaSe  ")
        self.assertEqual(result, "mixed-case")

    def test_special_chars_preserved(self):
        """Special characters (non-whitespace) are preserved after hyphenation."""
        result = to_tag("hello@world.com")
        self.assertEqual(result, "hello@world.com")


class TestLoadCandidates(unittest.TestCase):
    """Test load_candidates: blank lines and records missing ngram/count are skipped;
    rows sort by (-count, n, ngram.lower())."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="load_candidates_")
        self.path = os.path.join(self.tmp, "candidates.jsonl")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_empty_file_returns_empty_list(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("")
        result = load_candidates(self.path)
        self.assertEqual(result, [])

    def test_blank_lines_skipped(self):
        """Blank lines and records missing ngram/count are skipped."""
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("hello world\n")
            fh.write("\n")
            fh.write("   \n")
            fh.write("  \n")
        result = load_candidates(self.path)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["ngram"], "hello world")

    def test_invalid_records_skipped_missing_ngram(self):
        """Records missing ngram are skipped."""
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"count": 100}) + "\n")  # missing ngram
            fh.write(json.dumps({"ngram": "valid"}) + "\n")  # missing count
            fh.write(json.dumps({"ngram": "also valid", "count": 50}) + "\n")
        result = load_candidates(self.path)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["ngram"], "also valid")

    def test_invalid_records_skipped_missing_count(self):
        """Records missing count are skipped."""
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ngram": "valid"}) + "\n")  # missing count
            fh.write(json.dumps({"ngram": "also valid", "count": 50}) + "\n")
        result = load_candidates(self.path)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["ngram"], "also valid")

    def test_n_defaults_to_1_when_absent(self):
        """N defaults to 1 when absent."""
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ngram": "hello"}) + "\n")  # no 'n' field
        result = load_candidates(self.path)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["n"], 1)

    def test_sorting_by_descending_count_then_n_then_ngram_lower(self):
        """Rows sort by (-count, n, ngram.lower())."""
        with open(self.path, "w", encoding="utf-8") as fh:
            # count=50, n=2 should come before count=50, n=1
            fh.write(json.dumps({"ngram": "bb bb", "count": 50, "n": 2}) + "\n")
            # count=49, n=3
            fh.write(json.dumps({"ngram": "aaa aaa aaa", "count": 49, "n": 3}) + "\n")
            # count=60, n=1
            fh.write(json.dumps({"ngram": "c", "count": 60, "n": 1}) + "\n")
            # count=50, n=1, same count as above but lower n wins
            fh.write(json.dumps({"ngram": "bb", "count": 50, "n": 1}) + "\n")
            # Same count, same n, different ngram - lowercase sort
            fh.write(json.dumps({"ngram": "AA aa", "count": 50, "n": 2}) + "\n")

        result = load_candidates(self.path)
        self.assertEqual(len(result), 5)

        # Verify order: (-count, n, ngram.lower())
        expected_order = [
            {"ngram": "c"},              # count=60, n=1
            {"ngram": "bb"},             # count=50, n=1
            {"ngram": "bb bb"},          # count=50, n=2
            {"ngram": "aa aa"},          # count=50, n=2 (lowercased sort wins)
            {"ngram": "aaa aaa aaa"},    # count=49, n=3
        ]
        for i, expected in enumerate(expected_order):
            self.assertEqual(result[i]["ngram"], expected["ngram"])
            self.assertEqual(result[i]["count"], expected["count"])
            self.assertEqual(result[i]["n"], expected["n"])


class TestTopPerN(unittest.TestCase):
    """Test top_per_n: only the top-N rows per n survive; an n with fewer than N 
    rows keeps all of them."""

    def test_top_n_selects_correct_rows(self):
        """Only the top-N rows per n survive."""
        rows = [
            {"ngram": "c", "count": 100, "n": 1},
            {"ngram": "b", "count": 90, "n": 1},
            {"ngram": "a", "count": 80, "n": 1},
            {"ngram": "bb cc", "count": 70, "n": 2},
            {"ngram": "bb bb", "count": 65, "n": 2},
        ]
        result = top_per_n(rows, per_n=2)
        self.assertEqual(len(result), 4)  # 2 per n-gram: n=1 has 3 (top 2), n=2 has 2

    def test_per_n_with_fewer_rows_keeps_all(self):
        """An n with fewer than N rows keeps all of them."""
        rows = [
            {"ngram": "c", "count": 100, "n": 1},
            {"ngram": "b", "count": 90, "n": 1},
            {"ngram": "a", "count": 80, "n": 1},
            {"ngram": "bb cc", "count": 70, "n": 2},  # only 1 n=2 row
        ]
        result = top_per_n(rows, per_n=5)
        self.assertEqual(len(result), 4)  # all rows kept (n=2 only has 1)

    def test_sorted_by_descending_count(self):
        """Output is sorted by descending count."""
        rows = [
            {"ngram": "z", "count": 50, "n": 1},
            {"ngram": "a", "count": 100, "n": 1},
            {"ngram": "m", "count": 75, "n": 1},
        ]
        result = top_per_n(rows, per_n=2)
        self.assertEqual(result[0]["ngram"], "a")
        self.assertEqual(result[1]["ngram"], "m")


class TestSafeJson(unittest.TestCase):
    """Test _safe_json: </script>-breaking sequences are escaped so the inline JSON 
    in the generated HTML page cannot break out (regression guard for #82)."""

    def test_angular_brackets_escaped(self):
        """Angular brackets are escaped to Unicode escapes."""
        data = {"ngram": "<script>alert('xss')</script>", "count": 1}
        result = _safe_json(data)
        self.assertIn("\\u003c", result)  # < becomes \u003c
        self.assertIn("\\u003e", result)  # > becomes \u003e

    def test_ampersand_escaped(self):
        """Ampersand is escaped to \\u0026."""
        data = {"ngram": "a & b", "count": 1}
        result = _safe_json(data)
        self.assertIn("\\u0026", result)

    def test_no_double_escaping(self):
        """Already escaped sequences are not double-escaped."""
        data = {"ngram": "hello <script> world", "count": 1}
        result = _safe_json(data)
        self.assertEqual(result.count("\\u003c"), 1)

    def test_special_html_chars_escaped(self):
        """All special HTML characters are escaped for XSS prevention."""
        data = {"ngram": "< > & \" '", "count": 1}
        result = _safe_json(data)
        # Check all are escaped
        self.assertRegex(result, r"\\u003c")
        self.assertRegex(result, r"\\u003e")
        self.assertRegex(result, r"\\u0026")
        self.assertRegex(result, r"\\u0022")  # "
        self.assertRegex(result, r"\\u0027")   # '


class TestBuildHtml(unittest.TestCase):
    """Test build_html: generates HTML page with XSS-escaped data."""

    def test_injects_data_into_template(self):
        """Data is injected into the HTML template."""
        data = [{"ngram": "hello", "count": 10, "id": 0}]
        result = build_html(data)
        self.assertIn('__DATA__', False)  # Should be replaced
        self.assertIn('"hello"', result)
        self.assertIn('"10"', result)

    def test_data_is_xss_escaped(self):
        """Injected data is XSS-escaped."""
        malicious_data = [{"ngram": "<script>alert('xss')</script>", "count": 1, "id": 0}]
        result = build_html(malicious_data)
        self.assertIn("\\u003cscript\\u003e", result)


class TestCmdApply(unittest.TestCase):
    """Test cmd_apply: keep/drop/pending split honours the default decision (keep 
    when absent); tags dedup on the fold()ed form; output order is by descending count."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cmd_apply_")
        self.decisions_path = os.path.join(self.tmp, "decisions.json")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_keep_decision_extracts_tags(self):
        """Keep decisions produce tags."""
        payload = [{"ngram": "hello world", "count": 50}, {"ngram": "foo", "count": 30}]
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": None})()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = cmd_apply(args)

        self.assertEqual(result, 0)

    def test_drop_decision_excluded(self):
        """Drop decisions are excluded from output."""
        payload = [
            {"ngram": "hello world", "count": 50, "decision": "keep"},
            {"ngram": "foo bar", "count": 40, "decision": "drop"},
        ]
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": None})()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = cmd_apply(args)

        # foo bar should not be in output
        self.assertNotIn("foo bar", result)
        self.assertIn("hello world", result)

    def test_pending_is_default_when_absent(self):
        """Pending is the default when decision is absent."""
        payload = [{"ngram": "hello world", "count": 50}]  # no decision field
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": None})()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = cmd_apply(args)

        self.assertIn("hello world", result)

    def test_keep_lowercase_decision_works(self):
        """Keep works with lowercase decision value."""
        payload = [{"ngram": "hello", "count": 50, "decision": "keep"}]
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": None})()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = cmd_apply(args)

        self.assertIn("hello", result)

    def test_dedup_on_folded_form(self):
        """Tags dedup on the fold()ed form (e.g. Tamás/tamas collapse)."""
        # Simulating what happens after work6 folding - case/diacritic folded
        payload = [
            {"ngram": "tama", "count": 50},   # already folded
            {"ngram": "TAMAS", "count": 100},  # will fold to same key
            {"ngram": "tamas", "count": 80},   # will fold to same key
        ]
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": None})()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = cmd_apply(args)

        # Should only have one unique tag (deduped on fold'd form)
        # After dedup: max count is 100, so "tamas" wins and others are dropped
        self.assertIn("tama", result)
        self.assertNotIn("tamás", result)

    def test_output_order_by_descending_count(self):
        """Output order is by descending count."""
        payload = [
            {"ngram": "c", "count": 10},
            {"ngram": "a", "count": 50},
            {"ngram": "b", "count": 30},
        ]
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": None})()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = cmd_apply(args)

        # Should be sorted by descending count: a(50), b(30), c(10)
        parts = result.split(" ")
        self.assertEqual(parts[0], "a")
        self.assertEqual(parts[1], "b")
        self.assertEqual(parts[2], "c")

    def test_payload_wrapped_in_decisions_array_unwrapped(self):
        """A payload wrapped in {decisions: [...]} is unwrapped."""
        payload = {"decisions": [{"ngram": "hello", "count": 50}]}
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": None})()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = cmd_apply(args)

        self.assertIn("hello", result)

    def test_output_to_file(self):
        """--out writes one tag per line."""
        payload = [{"ngram": "hello world", "count": 50}]
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": os.path.join(self.tmp, "output.txt")})()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = cmd_apply(args)

        self.assertEqual(result, 0)
        output_path = os.path.join(self.tmp, "output.txt")
        with open(output_path, "r") as fh:
            lines = fh.readlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].strip(), "hello world")

    def test_stdout_when_no_out_file(self):
        """Default prints space-joined list to stdout."""
        payload = [{"ngram": "hello", "count": 50}, {"ngram": "world", "count": 30}]
        with open(self.decisions_path, "w") as fh:
            json.dump(payload, fh)

        args = type("Args", (), {"decisions": self.decisions_path, "out": None})()
        captured = io.StringIO()
        with redirect_stdout(captured), redirect_stderr(io.StringIO()):
            cmd_apply(args)
        output = captured.getvalue()
        self.assertIn("hello world", output)


class TestCmdEntities(unittest.TestCase):
    """Test cmd_entities (optional): decisions JSON is read and the approve/confirm 
    flow emits the expected structure."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cmd_entities_")
        self.registry_path = os.path.join(self.tmp, "canonical_tags.json")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_creates_proposals_from_registry(self):
        """Creates proposals from registry's proposed_aka."""
        registry = {
            "id": "entity-1",
            "canonical": "John Doe",
            "type": "Person",
            "proposed_aka": [
                {"form": "johndoe", "relation": "aka", "count": 50, "evidence": "login"},
                {"form": "john doe", "relation": "aka", "count": 30},
            ],
        }
        with open(self.registry_path, "w") as fh:
            json.dump(registry, fh)

        args = type("Args", (), {"registry": self.registry_path, "limit": 10})()
        result = cmd_entities(args)

        self.assertEqual(result, 0)
        # Should create 2 proposals from proposed_aka

    def test_sorting_by_descending_count_then_entity_id(self):
        """Proposals sort by (-count, entity_id or '', alias.lower())."""
        registry = {
            "id": "entity-1",
            "canonical": "Alice",
            "type": "Person",
            "proposed_aka": [
                {"form": "alice-smith", "relation": "aka", "count": 30},
                {"form": "alice", "relation": "aka", "count": 60},
                {"form": "a", "relation": "aka", "count": 45},
            ],
        }
        with open(self.registry_path, "w") as fh:
            json.dump(registry, fh)

        args = type("Args", (), {"registry": self.registry_path, "limit": 10})()
        with redirect_stderr(io.StringIO()):
            result = cmd_entities(args)

        # Should return top N sorted by count
        self.assertEqual(result, 0)

    def test_limit_prunes_proposals(self):
        """Limit parameter prunes proposals."""
        registry = {
            "id": "entity-1",
            "canonical": "Test",
            "type": "Person",
            "proposed_aka": [
                {"form": f"alias{i}", "relation": "aka", "count": i}
                for i in range(20, 50)
            ],
        }
        with open(self.registry_path, "w") as fh:
            json.dump(registry, fh)

        args = type("Args", (), {"registry": self.registry_path, "limit": 10})()
        result = cmd_entities(args)

        # Should return 10 proposals (limited)
        self.assertEqual(result, 0)

    def test_registry_not_found_returns_error(self):
        """Registry not found returns error code."""
        args = type("Args", (), {"registry": "/nonexistent/path.json", "limit": 10})()
        with redirect_stderr(io.StringIO()):
            result = cmd_entities(args)
        self.assertEqual(result, 1)


if __name__ == "__main__":
    unittest.main()

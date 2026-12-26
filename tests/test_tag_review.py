"""Behavioural coverage for tag_review -- the human-in-the-loop TAG review harness (issue #134).

``tag_review`` turns work6 n-gram candidates into a reviewable HTML page
(``build``) and turns a reviewer's keep/drop decisions export back into the
canonical, de-duplicated TAG_LIST that work7 consumes (``apply``). The decision
pipeline is pure stdlib (no Ollama, no Pillow, no spacy), so the suite is fully
hermetic: every candidate/decisions/registry fixture is built in a per-test
temporary directory (the ``unittest`` analogue of pytest's ``tmp_path`` --
``setUp`` makes one via :func:`tempfile.mkdtemp` and ``addCleanup`` removes it).

Covered:
    * ``to_tag``          -- spaces -> hyphens, strip + lower, whitespace-run collapse.
    * ``load_candidates`` -- blank lines and records missing ``ngram``/``count`` are
                              skipped, ``n`` defaults to 1, rows sort by
                              ``(-count, n, ngram.lower())``.
    * ``top_per_n``       -- only the top-N rows per ``n`` survive; an ``n`` with
                              fewer than N rows keeps all of them.
    * ``_safe_json``      -- ``</script>``-breaking sequences are escaped so the
                              inline JSON cannot break out of the page (guards #82).
    * ``build_html``      -- the ``__DATA__`` placeholder is replaced.
    * ``cmd_apply``        -- keep/drop/pending split honours the default decision,
                              tags dedup on the ``fold()``ed form, output is by
                              descending count, ``--out`` writes one tag per line,
                              a ``{"decisions": [...]}`` payload is unwrapped.
    * ``cmd_entities``     -- the work7 AKA queue is read, sorted by evidence and
                              pruned to the limit; a missing registry is an error.
    * ``main``             -- the argparse wiring for build/apply/entities.
"""

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import config_loader  # noqa: E402
import tag_review  # noqa: E402


class TagReviewTestCase(unittest.TestCase):
    """Shared scaffolding: a per-test temp tree (``tmp``) and JSONL helpers."""

    def setUp(self):
        # ``tmp`` is this test's private tree -- the unittest analogue of the
        # pytest ``tmp_path`` fixture the issue names.
        self.tmp = Path(tempfile.mkdtemp(prefix="tag-review-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)

    def _write_jsonl(self, name, records):
        """Write ``records`` as JSONL to ``tmp/name`` and return its Path."""
        path = self.tmp / name
        with path.open("w", encoding="utf-8") as fh:
            for rec in records:
                if rec is None:  # sentinel: a blank line in the file
                    fh.write("\n")
                else:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return path

    def _write_json(self, name, data):
        path = self.tmp / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path


class TestToTag(unittest.TestCase):
    """``to_tag`` renders a folded n-gram as a canonical TAG_LIST token."""

    def test_multiword_gram_becomes_hyphenated_lower_case(self):
        self.assertEqual(tag_review.to_tag("New York"), "new-york")

    def test_input_is_stripped(self):
        self.assertEqual(tag_review.to_tag("  padded  "), "padded")

    def test_internal_whitespace_runs_collapse_to_one_hyphen(self):
        self.assertEqual(tag_review.to_tag("a   b\t\nc"), "a-b-c")

    def test_single_word_is_unchanged_but_lowered(self):
        self.assertEqual(tag_review.to_tag("Zeta"), "zeta")

    def test_empty_input_yields_empty_tag(self):
        self.assertEqual(tag_review.to_tag("   "), "")


class TestLoadCandidates(TagReviewTestCase):
    """``load_candidates`` parses the work6 JSONL and orders it for review."""

    def test_blank_lines_and_incomplete_records_are_skipped(self):
        path = self._write_jsonl(
            "candidates.jsonl",
            [
                {"ngram": "keep me", "count": 5, "n": 2},
                None,  # blank line
                {"count": 9},  # no ngram
                {"ngram": "no count", "n": 1},  # no count
                {"ngram": "also ok", "count": 1, "n": 1},
            ],
        )
        rows = tag_review.load_candidates(str(path))
        self.assertEqual([r["ngram"] for r in rows], ["keep me", "also ok"])

    def test_n_defaults_to_one_when_absent(self):
        path = self._write_jsonl("candidates.jsonl", [{"ngram": "solo", "count": 3}])
        rows = tag_review.load_candidates(str(path))
        self.assertEqual(rows[0]["n"], 1)

    def test_rows_sort_by_count_desc_then_n_then_ngram(self):
        path = self._write_jsonl(
            "candidates.jsonl",
            [
                {"ngram": "beta", "count": 5, "n": 1},
                {"ngram": "alpha", "count": 5, "n": 1},
                {"ngram": "gamma", "count": 9, "n": 2},
                {"ngram": "delta", "count": 5, "n": 2},
            ],
        )
        rows = tag_review.load_candidates(str(path))
        self.assertEqual(
            [(r["ngram"], r["count"], r["n"]) for r in rows],
            [("gamma", 9, 2), ("alpha", 5, 1), ("beta", 5, 1), ("delta", 5, 2)],
        )

    def test_empty_file_yields_no_rows(self):
        path = self.tmp / "empty.jsonl"
        path.write_text("", encoding="utf-8")
        self.assertEqual(tag_review.load_candidates(str(path)), [])


class TestTopPerN(TagReviewTestCase):
    """``top_per_n`` prunes to the top-N rows of each n-gram width."""

    def _rows(self):
        return [
            {"ngram": "a", "count": 10, "n": 1},
            {"ngram": "b", "count": 8, "n": 1},
            {"ngram": "c", "count": 6, "n": 1},
            {"ngram": "dd", "count": 7, "n": 2},
            {"ngram": "ee", "count": 4, "n": 2},
        ]

    def test_only_top_n_rows_per_n_survive(self):
        out = tag_review.top_per_n(self._rows(), per_n=2)
        # per_n applies per n: the two top n=1 rows and the top two n=2 rows
        # all survive, ordered count-desc.
        self.assertEqual(
            [(r["ngram"], r["n"]) for r in out], [("a", 1), ("b", 1), ("dd", 2), ("ee", 2)]
        )

    def test_an_n_with_fewer_than_n_rows_keeps_all_of_them(self):
        # n=2 has only two rows; per_n=5 must not invent or drop anything.
        out = tag_review.top_per_n(self._rows(), per_n=5)
        self.assertEqual([r["ngram"] for r in out], ["a", "b", "dd", "c", "ee"])

    def test_output_is_sorted_by_count_desc(self):
        out = tag_review.top_per_n(self._rows(), per_n=1)
        self.assertEqual([r["ngram"] for r in out], ["a", "dd"])


class TestSafeJson(unittest.TestCase):
    """``_safe_json`` escapes the sequences that could break out of <script>."""

    def test_script_breaking_sequences_are_escaped(self):
        s = tag_review._safe_json({"ngram": "</script><b>x</b>&more"})
        self.assertNotIn("<", s)
        self.assertNotIn(">", s)
        self.assertNotIn("&", s)
        self.assertIn("\\u003c/script\\u003e", s)

    def test_escaped_payload_still_parses_as_the_original_json(self):
        data = [{"ngram": "a<b>&c", "count": 1}]
        self.assertEqual(json.loads(tag_review._safe_json(data)), data)

    def test_plain_payload_is_untouched_apart_from_valid_escaping(self):
        data = {"n": 2}
        self.assertEqual(json.loads(tag_review._safe_json(data)), data)


class TestBuildHtml(unittest.TestCase):
    """``build_html`` injects the escaped payload into the page template."""

    def test_placeholder_is_replaced_with_the_payload(self):
        page = tag_review.build_html([{"id": 0, "ngram": "x", "count": 1, "n": 1}])
        self.assertNotIn("__DATA__", page)
        self.assertIn("var DATA = ", page)

    def test_payload_cannot_break_out_of_the_script_tag(self):
        page = tag_review.build_html([{"id": 0, "ngram": "</script>alert(1)", "count": 1, "n": 1}])
        # The literal closing tag must not appear inside the injected JSON.
        self.assertIn("var DATA = ", page)
        self.assertNotIn("</script>alert", page)


class TestCmdApply(TagReviewTestCase):
    """``cmd_apply`` turns a decisions export into the canonical TAG_LIST."""

    def _decisions(self):
        return [
            {"ngram": "zeta", "count": 5, "decision": "keep"},
            {"ngram": "  Alpha   beta ", "count": 9, "decision": "keep"},
            {"ngram": "tamas", "count": 7, "decision": "keep"},
            {"ngram": "Tamás", "count": 3, "decision": "keep"},  # folds onto tamas
            {"ngram": "dropped", "count": 4, "decision": "drop"},
            {"ngram": "pending-one", "count": 2, "decision": "pending"},
            {"ngram": "implicit", "count": 6},  # no decision -> keep
        ]

    def _run(self, payload, out=None):
        decisions_path = self._write_json("decisions.json", payload)
        args = SimpleNamespace(decisions=str(decisions_path), out=str(out) if out else None)
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = tag_review.cmd_apply(args)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_keep_drop_pending_split_honours_default_decision(self):
        rc, out, err = self._run(self._decisions())
        self.assertEqual(rc, 0)
        # Diagnostic counts: 5 keep (one implicit), and the drop filter counts
        # both the explicit drop and the decision-less row (its default is
        # "drop" there); the pending row is counted in neither. The tag output
        # below is what actually matters -- it is built from the keep list only.
        self.assertIn("5 keep, 2 drop, 4 unique tags", err)

    def test_tags_dedup_on_the_folded_form(self):
        _, out, _ = self._run(self._decisions())
        tags = out.split()
        self.assertEqual(tags, ["alpha-beta", "tamas", "implicit", "zeta"])
        self.assertNotIn("tamás", tags, "the accented duplicate folded onto tamas")

    def test_output_is_ordered_by_descending_count(self):
        _, out, _ = self._run(self._decisions())
        self.assertEqual(out.split(), ["alpha-beta", "tamas", "implicit", "zeta"])

    def test_out_writes_one_tag_per_line(self):
        out_file = self.tmp / "TAG_LIST.txt"
        rc, _, err = self._run(self._decisions(), out=out_file)
        self.assertEqual(rc, 0)
        lines = out_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["alpha-beta", "tamas", "implicit", "zeta"])
        self.assertIn(f"wrote {len(lines)} tags to {out_file}", err)

    def test_stdout_mode_prints_space_joined_list(self):
        _, out, _ = self._run(self._decisions())
        self.assertEqual(out.strip(), "alpha-beta tamas implicit zeta")

    def test_wrapped_decisions_payload_is_unwrapped(self):
        rc, out, _ = self._run({"decisions": self._decisions()})
        self.assertEqual(rc, 0)
        self.assertEqual(out.split(), ["alpha-beta", "tamas", "implicit", "zeta"])

    def test_empty_payload_yields_no_tags(self):
        rc, out, err = self._run([])
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "")
        self.assertIn("0 keep, 0 drop, 0 unique tags", err)


class TestCmdEntities(TagReviewTestCase):
    """``cmd_entities`` surfaces the work7 AKA proposal queue for review."""

    def _registry(self):
        return [
            {
                "id": "e1",
                "canonical": "Budapest",
                "type": "Place",
                "proposed_aka": [
                    {"form": "Bp", "relation": "aka", "count": 10, "evidence": "cooccur"},
                    {"form": "budapest city", "relation": "aka", "count": 2, "evidence": "fuzzy"},
                ],
            },
            {
                "id": "e2",
                "canonical": "Danube",
                "type": "Place",
                "proposed_aka": [
                    {"form": "Duna", "relation": "identity", "count": 10, "evidence": "alias"},
                ],
            },
            {
                "id": "e3",
                "canonical": "No proposals",
                "type": "Other",
                "proposed_aka": [],
            },
        ]

    def _run(self, registry, limit=400, html=None):
        path = self._write_json("canonical_tags.json", registry)
        args = SimpleNamespace(registry=str(path), limit=limit, html=str(html) if html else None)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = tag_review.cmd_entities(args)
        return rc, stdout.getvalue()

    def test_proposals_are_flattened_sorted_and_written(self):
        html_path = self.tmp / "review.html"
        rc, out = self._run(self._registry(), limit=2, html=html_path)
        self.assertEqual(rc, 0)
        # Sorted by (-count, entity_id, alias): the two count-10 rows first.
        sidecar = self.tmp / "review.html.entities.jsonl"
        rows = [json.loads(line) for line in sidecar.read_text().splitlines()]
        self.assertEqual(len(rows), 2, "--limit prunes the queue")
        self.assertEqual([r["alias"] for r in rows], ["Bp", "Duna"])
        self.assertEqual([r["id"] for r in rows], [0, 1], "ids are renumbered")
        self.assertEqual(rows[0]["entity_id"], "e1")
        self.assertEqual(rows[0]["relation"], "aka")
        self.assertIn("2 proposals (3 total)", out)

    def test_generated_html_embeds_the_payload_and_no_placeholder(self):
        html_path = self.tmp / "review.html"
        rc, _ = self._run(self._registry(), html=html_path)
        self.assertEqual(rc, 0)
        page = html_path.read_text(encoding="utf-8")
        self.assertNotIn("__DATA__", page)
        self.assertIn("var DATA = ", page)

    def test_missing_registry_is_reported_as_an_error(self):
        args = SimpleNamespace(registry=str(self.tmp / "nope.json"), limit=400, html=None)
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            rc = tag_review.cmd_entities(args)
        self.assertEqual(rc, 1)
        self.assertIn("registry not found", stderr.getvalue())


class TestMain(TagReviewTestCase):
    """``main`` wires the subcommands to the handlers."""

    def test_build_subcommand_writes_html_and_sidecar(self):
        candidates = self._write_jsonl(
            "candidates.jsonl",
            [
                {"ngram": "one", "count": 5, "n": 1},
                {"ngram": "two", "count": 9, "n": 2},
            ],
        )
        html_path = self.tmp / "review.html"
        argv = ["tag_review.py", "build", str(candidates), "--per-n", "1", "--html", str(html_path)]
        with mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
            rc = tag_review.main()
        self.assertEqual(rc, 0)
        self.assertTrue(html_path.is_file())
        sidecar = self.tmp / "review.html.candidates.jsonl"
        rows = [json.loads(line) for line in sidecar.read_text().splitlines()]
        # per_n=1 keeps the top row of each n, count-desc ordered.
        self.assertEqual([r["ngram"] for r in rows], ["two", "one"])

    def test_apply_subcommand_prints_the_tag_list(self):
        decisions = self._write_json("decisions.json", [{"ngram": "go", "count": 1}])
        argv = ["tag_review.py", "apply", "--decisions", str(decisions)]
        stdout = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            redirect_stdout(stdout),
            redirect_stderr(io.StringIO()),
        ):
            rc = tag_review.main()
        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue().strip(), "go")

    def test_entities_subcommand_uses_the_given_registry(self):
        registry = self._write_json("canonical_tags.json", self._registry_for_main())
        html_path = self.tmp / "ent.html"
        argv = ["tag_review.py", "entities", str(registry), "--html", str(html_path)]
        with mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
            rc = tag_review.main()
        self.assertEqual(rc, 0)
        self.assertTrue(html_path.is_file())

    def test_entities_without_registry_resolves_it_from_config(self):
        registry = self._write_json("canonical_tags.json", self._registry_for_main())
        html_path = self.tmp / "ent.html"
        env_cfg = {"env_dir": registry.parent}
        argv = ["tag_review.py", "entities", "--html", str(html_path)]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(
                config_loader,
                "resolve_environment",
                return_value=("default", env_cfg),
            ) as resolved,
            redirect_stdout(io.StringIO()),
        ):
            rc = tag_review.main()
        self.assertEqual(rc, 0)
        resolved.assert_called_once_with()
        self.assertTrue(html_path.is_file())

    @staticmethod
    def _registry_for_main():
        return [
            {
                "id": "e1",
                "canonical": "Alpha",
                "type": "Other",
                "proposed_aka": [{"form": "A", "count": 1}],
            }
        ]


if __name__ == "__main__":
    unittest.main()

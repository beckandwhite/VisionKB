"""Behavioural coverage for work6 -- the n-gram TAG candidate miner (issue #136).

``work6`` mines frequent 1/2/3-gram candidates from the work1 vision answers:
it loads the answers JSONL, folds + stopword-filters the token stream, counts
n-grams over the *filtered* adjacency, flattens to rows and writes the
artifact. All of the mining logic is pure stdlib (no Ollama, no Pillow, no
spacy), so the suite is fully hermetic: every input JSONL and stopword fixture
is built in a per-test temporary directory (``setUp`` makes one via
:func:`tempfile.mkdtemp` and ``addCleanup`` removes it), and ``main`` is
driven with a patched ``config_loader.resolve_environment`` so it never
touches the real ``.workspace/``.

Covered:
    * ``load_answers``   -- the shared tolerant reader (via ``io_util``):
                             malformed/blank lines skipped, dict-vs-str output.
    * ``tokenize``       -- case/diacritic folding, stopword removal, the
                             single-char and all-digit drops, and the
                             diacritic-aware ``NAME_TOKENS`` shape keeping
                             Hungarian tokens and hyphenated compounds whole.
    * ``count_ngrams``   -- n-grams form over the filtered stream (adjacency
                             after stopword removal); texts shorter than ``n``
                             contribute nothing for that ``n``; empty counters
                             are dropped from the return dict.
    * ``load_stopwords`` -- defaults always present; a custom file adds
                             lower-cased tokens; ``#`` comments and blanks are
                             ignored; ``path=None`` keeps defaults only.
    * ``flatten``         -- rows below ``min_count`` excluded; the
                             ``(-count, n, ngram.lower())`` sort order.
    * ``write_result``    -- the JSONL artifact round-trips, ``run_id`` is a
                             fresh uuid4 hex per call, and ``meta`` carries
                             ``min_count`` and per-n counts.
    * ``main``            -- the CLI honours the explicit flags and the config
                             defaults, and fails loudly on bad input.
"""

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import work6  # noqa: E402


class Work6TestCase(unittest.TestCase):
    """Shared scaffolding: a per-test temp tree (``tmp``) and fixture helpers."""

    def setUp(self):
        # ``tmp`` is this test's private tree -- the unittest analogue of the
        # pytest ``tmp_path`` fixture the issue names.
        self.tmp = Path(tempfile.mkdtemp(prefix="work6-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)

    def _write_lines(self, name, lines):
        """Create ``tmp/name`` from ``lines`` (str or None) and return its Path."""
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(line + "\n" for line in lines if line is not None), encoding="utf-8"
        )
        return path

    def _write_stopwords(self, name, lines):
        """Create a stopword-file fixture ``tmp/name`` and return its Path."""
        path = self.tmp / name
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        return path


# --------------------------------------------------------------------------- #
# load_answers -- the shared tolerant reader (re-exported by work6).
# --------------------------------------------------------------------------- #
class TestLoadAnswers(Work6TestCase):
    def test_only_records_with_a_truthy_dict_answer_yield_text(self):
        path = self._write_lines(
            "work1_generic.jsonl",
            [
                json.dumps({"output": {"answer": "a cat on a mat"}}),
                json.dumps({"output": {"answer": ""}}),  # falsy -> skipped
                json.dumps({"output": {}}),  # no answer key -> skipped
                json.dumps({"output": None}),  # non-dict, falsy -> skipped
                json.dumps({"output": ["not", "a", "dict"]}),  # non-dict -> skipped
                json.dumps({"no_output": True}),  # missing key -> skipped
            ],
        )
        self.assertEqual(list(work6.load_answers(path)), ["a cat on a mat"])

    def test_malformed_and_blank_lines_are_skipped_not_crashed(self):
        path = self._write_lines(
            "work1_generic.jsonl",
            [
                "{not json at all",
                "",  # blank line
                json.dumps({"output": {"answer": "survivor"}}),
                "   ",  # whitespace-only line
                '{"broken": ',
            ],
        )
        self.assertEqual(list(work6.load_answers(path)), ["survivor"])

    def test_plain_string_output_is_accepted(self):
        # The consolidated reader is the most-tolerant variant: both a dict
        # ``output`` with an ``answer`` and a plain ``str`` ``output`` yield.
        path = self._write_lines(
            "work1_generic.jsonl",
            [
                json.dumps({"output": "a bare string answer"}),
                json.dumps({"output": ""}),  # falsy str -> skipped
            ],
        )
        self.assertEqual(list(work6.load_answers(path)), ["a bare string answer"])

    def test_missing_file_raises(self):
        missing = self.tmp / "does_not_exist.jsonl"
        with self.assertRaises(FileNotFoundError):
            list(work6.load_answers(missing))


# --------------------------------------------------------------------------- #
# tokenize -- folding, stopword removal, and the NAME_TOKENS word shape.
# --------------------------------------------------------------------------- #
class TestTokenize(unittest.TestCase):
    def test_tokens_are_case_and_diacritic_folded(self):
        tokens = work6.tokenize("Tamás MACOS Gyöngy", set())
        self.assertEqual(tokens, ["tamas", "macos", "gyongy"])

    def test_english_and_hungarian_stopwords_are_removed(self):
        tokens = work6.tokenize("the cat and the dog", work6.DEFAULT_STOPWORDS)
        self.assertEqual(tokens, ["cat", "dog"])
        # Hungarian function words fold through the same filter.
        tokens = work6.tokenize("egy macskászüllem", work6.DEFAULT_STOPWORDS)
        self.assertEqual(tokens, ["macskaszullem"])

    def test_single_char_and_all_digit_tokens_drop(self):
        # NAME_TOKENS has no digit class, so "42" never matches at all; the
        # lone "x" of "x9" is a single-char token and drops with "a"/"b".
        tokens = work6.tokenize("a b cat 42 7 x9", set())
        self.assertEqual(tokens, ["cat"])

    def test_hyphenated_compounds_stay_one_token(self):
        # The NAME_TOKENS joiners keep "Wi-Fi" whole rather than splitting it.
        tokens = work6.tokenize("a Wi-Fi router", set())
        self.assertEqual(tokens, ["wi-fi", "router"])

    def test_empty_or_stopword_only_text_yields_no_tokens(self):
        self.assertEqual(work6.tokenize("", set()), [])
        self.assertEqual(work6.tokenize("the a an", work6.DEFAULT_STOPWORDS), [])


# --------------------------------------------------------------------------- #
# count_ngrams -- windows over the filtered stream.
# --------------------------------------------------------------------------- #
class TestCountNgrams(unittest.TestCase):
    def test_ngrams_form_over_the_filtered_stream(self):
        # "the ... on ..." -- stopwords removed, so the surviving tokens are
        # adjacent in the *filtered* stream and form the counted n-grams.
        counters = work6.count_ngrams(["the cat sat on the mat"], [1, 2], work6.DEFAULT_STOPWORDS)
        self.assertEqual(dict(counters[1]), {"cat": 1, "sat": 1, "mat": 1})
        self.assertEqual(dict(counters[2]), {"cat sat": 1, "sat mat": 1})
        self.assertNotIn(3, counters, "n=3 was not requested")

    def test_stopword_removal_creates_the_adjacency(self):
        # "cat sat mat": with "sat" stopped out, "cat" and "mat" become
        # adjacent -- the pair must exist only because of the filtering.
        counters = work6.count_ngrams(["cat sat mat"], [2], {"sat"})
        self.assertEqual(dict(counters[2]), {"cat mat": 1})

    def test_text_shorter_than_n_contributes_nothing_for_that_n(self):
        # A single token can only form 1-grams; the 2/3 counters stay empty and
        # are dropped from the return dict.
        counters = work6.count_ngrams(["cat"], [1, 2, 3], set())
        self.assertEqual(list(counters), [1], "only the satisfiable n survives")
        self.assertEqual(dict(counters[1]), {"cat": 1})

    def test_empty_results_are_dropped_from_the_return_dict(self):
        # No text at all: every counter is empty, so none is returned.
        self.assertEqual(work6.count_ngrams([], [1, 2, 3], set()), {})
        # Only stopword text: same -- nothing to count, nothing returned.
        self.assertEqual(work6.count_ngrams(["the the"], [1, 2], work6.DEFAULT_STOPWORDS), {})

    def test_counts_accumulate_across_texts(self):
        counters = work6.count_ngrams(["cat mat", "cat mat dog"], [1], set())
        self.assertEqual(dict(counters[1]), {"cat": 2, "mat": 2, "dog": 1})


# --------------------------------------------------------------------------- #
# load_stopwords -- defaults plus an optional custom file overlay.
# --------------------------------------------------------------------------- #
class TestLoadStopwords(Work6TestCase):
    def test_path_none_keeps_defaults_only(self):
        words = work6.load_stopwords(None)
        self.assertEqual(words, set(work6.DEFAULT_STOPWORDS))
        self.assertIn("the", words)
        self.assertIn("az", words)  # Hungarian default present

    def test_custom_file_adds_lower_cased_tokens_and_keeps_defaults(self):
        path = self._write_stopwords(
            "extra_stopwords.txt",
            [
                "# a comment line",
                "  ",  # blank
                "Cat",  # must be lower-cased on add
                "MACSKA",
                "",
                "#another comment",
            ],
        )
        words = work6.load_stopwords(path)
        self.assertIn("cat", words)
        self.assertIn("macska", words)
        # The built-ins are always present, custom file or not.
        self.assertTrue(set(work6.DEFAULT_STOPWORDS) <= words)

    def test_comment_and_blank_lines_are_ignored(self):
        path = self._write_stopwords("sw.txt", ["# only comments", "", "   "])
        self.assertEqual(work6.load_stopwords(path), set(work6.DEFAULT_STOPWORDS))


# --------------------------------------------------------------------------- #
# flatten -- min_count filtering and the (-count, n, ngram.lower()) order.
# --------------------------------------------------------------------------- #
class TestFlatten(unittest.TestCase):
    def _counters(self):
        from collections import Counter

        return {
            1: Counter({"cat": 5, "dog": 5, "mat": 1}),
            2: Counter({"cat mat": 5, "dog run": 3}),
            3: Counter({"the cat mat": 1}),
        }

    def test_rows_below_min_count_are_excluded(self):
        rows = work6.flatten(self._counters(), min_count=2)
        ngrams = {r["ngram"] for r in rows}
        self.assertEqual(ngrams, {"cat", "dog", "cat mat", "dog run"})
        self.assertNotIn("mat", ngrams, "count 1 < min_count 2 is dropped")

    def test_min_count_one_keeps_everything(self):
        rows = work6.flatten(self._counters(), min_count=1)
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["count"] >= 1 for r in rows))

    def test_each_row_carries_the_full_schema(self):
        rows = work6.flatten(self._counters(), min_count=1)
        for row in rows:
            self.assertEqual(set(row), {"ngram", "count", "n"})
            self.assertIn(row["n"], (1, 2, 3))

    def test_sort_order_is_descending_count_then_n_then_ngram(self):
        rows = work6.flatten(self._counters(), min_count=1)
        keys = [(-r["count"], r["n"], r["ngram"].lower()) for r in rows]
        self.assertEqual(keys, sorted(keys), "rows follow the documented sort order")
        # Ties on count break by n, then by the lower-cased ngram.
        self.assertEqual(
            [r["ngram"] for r in rows[:2]], ["cat", "dog"], "1-grams precede 2-grams at equal count"
        )


# --------------------------------------------------------------------------- #
# write_result -- the JSONL artifact, run_id and meta envelope.
# --------------------------------------------------------------------------- #
class TestWriteResult(Work6TestCase):
    def test_rows_round_trip_through_the_artifact(self):
        out = self.tmp / "work6_tag_candidates.jsonl"
        rows = [
            {"ngram": "cat mat", "count": 5, "n": 2},
            {"ngram": "cat", "count": 5, "n": 1},
        ]
        counters = {1: {}, 2: {"cat mat": 5}}
        run_id, meta = work6.write_result(out, rows, counters, min_count=2)

        self.assertEqual(
            [json.loads(line) for line in out.read_text().splitlines()],
            rows,
            "the artifact contains exactly the rows, in order",
        )
        self.assertRegex(run_id, r"^[0-9a-f]{32}$", "run_id is a uuid4 hex digest")
        self.assertEqual(meta["run_id"], run_id)
        self.assertEqual(meta["min_count"], 2)
        self.assertEqual(meta["per_n"], {1: 0, 2: 1})
        datetime.fromisoformat(meta["generated_at"])  # a real, parseable timestamp

    def test_run_id_is_fresh_per_call(self):
        out = self.tmp / "out.jsonl"
        first = work6.write_result(out, [], {}, min_count=1)[0]
        second = work6.write_result(out, [], {}, min_count=1)[0]
        self.assertNotEqual(first, second, "each call mints a fresh run_id")
        self.assertEqual(out.read_text(), "", "no rows means an empty artifact")

    def test_per_n_counts_the_distinct_ngrams_per_n(self):
        from collections import Counter

        out = self.tmp / "out.jsonl"
        counters = {1: Counter({"cat": 3}), 2: Counter({"cat mat": 1, "dog run": 2})}
        _run_id, meta = work6.write_result(out, [], counters, min_count=1)
        self.assertEqual(meta["per_n"], {1: 1, 2: 2})


# --------------------------------------------------------------------------- #
# main -- the CLI wiring: flags, config defaults, and loud failures.
# --------------------------------------------------------------------------- #
class TestMain(Work6TestCase):
    def _run_main(self, argv, config=None):
        """Run work6.main() with patched argv/env; return (stdout, stderr)."""
        config = config or {
            "env_dir": self.tmp / "env",
            "works": [],
        }
        (self.tmp / "env").mkdir(exist_ok=True)
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(
                work6.config_loader, "resolve_environment", return_value=("default", config)
            ),
            mock.patch.object(sys, "argv", argv),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            work6.main()
        return out.getvalue(), err.getvalue()

    def _input_fixture(self):
        """A work1_generic.jsonl with two answers sharing 'cat mat'."""
        return self._write_lines(
            "env/work1_generic.jsonl",
            [
                json.dumps({"output": {"answer": "the cat mat on the mat"}}),
                json.dumps({"output": {"answer": "a cat mat photo"}}),
            ],
        )

    def test_happy_path_writes_the_artifact_and_summarises(self):
        self._input_fixture()
        out_path = self.tmp / "candidates.jsonl"
        summary, _err = self._run_main(
            [
                "work6.py",
                "--input",
                str(self.tmp / "env" / "work1_generic.jsonl"),
                "--output",
                str(out_path),
                "--ngrams",
                "1,2",
                "--min-count",
                "2",
            ]
        )
        rows = [json.loads(line) for line in out_path.read_text().splitlines()]
        # "mat" appears 3x across the two answers, "cat" 2x; the 2-gram
        # "cat mat" also reaches 2. Singletons ("photo", "mat photo") drop.
        self.assertEqual([r["ngram"] for r in rows], ["mat", "cat", "cat mat"])
        self.assertTrue(all(r["count"] >= 2 for r in rows), "min_count=2 applied")
        self.assertIn("Tag miner", summary)
        self.assertIn(str(out_path), summary)

    def test_config_defaults_and_result_file_work_entry(self):
        self._input_fixture()
        config = {
            "env_dir": self.tmp / "env",
            "works": [{"name": "work6", "result_file": "custom_tags.jsonl"}],
        }
        summary, _err = self._run_main(["work6.py"], config=config)
        expected = self.tmp / "env" / "custom_tags.jsonl"
        self.assertTrue(expected.is_file(), "the configured result_file is honoured")
        self.assertIn(str(expected), summary)

    def test_non_integer_ngrams_exits_loudly(self):
        self._input_fixture()
        with self.assertRaises(SystemExit) as ctx:
            self._run_main(
                [
                    "work6.py",
                    "--input",
                    str(self.tmp / "env" / "work1_generic.jsonl"),
                    "--ngrams",
                    "x,y",
                ]
            )
        self.assertIn("--ngrams must be a comma list of integers", str(ctx.exception))

    def test_empty_ngrams_list_exits_loudly(self):
        self._input_fixture()
        with self.assertRaises(SystemExit) as ctx:
            self._run_main(
                [
                    "work6.py",
                    "--input",
                    str(self.tmp / "env" / "work1_generic.jsonl"),
                    "--ngrams",
                    ",",
                ]
            )
        self.assertIn("must list at least one value", str(ctx.exception))

    def test_missing_input_exits_loudly(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run_main(["work6.py", "--input", str(self.tmp / "nope.jsonl")])
        self.assertIn("input not found", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

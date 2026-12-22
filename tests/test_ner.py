"""Behavioural coverage for ``ner.py`` -- the stdlib-only NER chain (issue #137).

``ner`` extracts People/Org/Location entities from the work1 vision answers.
The regex pre-pass (``candidates_in_line`` and its cleaning chain) is the
structure-based, stdlib-only layer that decides which raw strings become person
candidates at all; the fold/dedup chain (``norm_key``/``merge_people``) keeps
``Tamás``/``Tamas`` as one entity.

Scope is deliberately stdlib-only: spaCy is intentionally NOT installed in the
CI test venv, ``ner`` guards the import behind ``try/except ImportError``
(issue #29), and this suite never exercises ``iter_spacy_long`` (no model
download). ``load_answers`` is exercised through ``ner.load_answers`` with
tempfile fixtures; malformed JSONL lines are skipped, not crashed.

Covered:
    * ``norm_key``          -- sorted-pair keys for 2-token names, order kept
                               for 3+, case/diacritic folding, noise filters.
    * ``clean_name``        -- NON_NAME/digit/single-letter/ALLCAPS drops.
    * ``strip_suffix``      -- title suffixes, punctuation, trailing junk,
                               time-of-day fragments, whitespace trimming.
    * ``clean_entity_text`` -- newline/slash/comma normalisation, leading
                               article removal, whitespace collapse.
    * ``has_digit_noise``   -- digit detection.
    * ``candidates_in_line``-- LIST_CONTEXT gating, "initials" skip, ``;``
                               chunk split, Western->HU reversal, 1-3 token
                               bound, case/diacritic requirement, the
                               fewer-than-2-candidates rule.
    * ``to_record``         -- record schema, diacritic-preferred display,
                               ALLCAPS penalty, frequency tie-break.
    * ``iter_persons``      -- variants bucketed per canonical key with a
                               summed count, across texts and lines.
    * ``merge_people``      -- Person groups merged by canonical key, counts
                               summed, non-Person/token-less groups skipped.
    * ``keep_orgloc``       -- short displays and single noise tokens dropped.
    * ``keep_person``       -- noise/digit-only displays dropped.
    * ``load_answers``      -- dict and plain-str outputs, malformed and
                               blank lines skipped.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ner  # noqa: E402


class NormKeyTests(unittest.TestCase):
    def test_two_token_names_key_on_sorted_pair(self):
        self.assertEqual(ner.norm_key(["Kovacs", "Tamas"]), ner.norm_key(["Tamas", "Kovacs"]))
        self.assertEqual(ner.norm_key(["Tamas", "Kovacs"]), ("kovacs", "tamas"))

    def test_three_plus_token_names_keep_order(self):
        self.assertNotEqual(
            ner.norm_key(["John", "Michael", "Smith"]),
            ner.norm_key(["Smith", "Michael", "John"]),
        )
        self.assertEqual(ner.norm_key(["John", "Michael", "Smith"]), ("john", "michael", "smith"))

    def test_folding_collapses_case_and_diacritic_variants(self):
        self.assertEqual(ner.norm_key(["Tamás"]), ner.norm_key(["TAMAS"]))
        self.assertEqual(ner.norm_key(["Tamás"]), ("tamas",))

    def test_noise_and_single_letter_tokens_dropped(self):
        self.assertEqual(ner.norm_key(["The", "Alice", "X"]), ("alice",))

    def test_single_letter_with_diacritic_kept(self):
        self.assertEqual(ner.norm_key(["É"]), ("e",))

    def test_empty_token_list_yields_empty_key(self):
        self.assertEqual(ner.norm_key([]), ())


class CleanNameTests(unittest.TestCase):
    def test_non_name_tokens_dropped(self):
        self.assertEqual(ner.clean_name(["Teams", "Alice"]), ["Alice"])

    def test_digit_tokens_dropped(self):
        self.assertEqual(ner.clean_name(["123", "Bob"]), ["Bob"])

    def test_single_letters_dropped_unless_diacritic(self):
        self.assertEqual(ner.clean_name(["X", "É"]), ["É"])

    def test_two_char_allcaps_dropped_unless_diacritic(self):
        self.assertEqual(ner.clean_name(["JO", "ÁB", "Al"]), ["ÁB", "Al"])

    def test_real_name_tokens_survive_with_original_case(self):
        self.assertEqual(ner.clean_name(["Alice", "Smith"]), ["Alice", "Smith"])

    def test_empty_token_list_yields_empty_list(self):
        self.assertEqual(ner.clean_name([]), [])


class StripSuffixTests(unittest.TestCase):
    def test_dash_title_suffix_stripped(self):
        self.assertEqual(ner.strip_suffix("Alice - speaker"), "Alice")
        self.assertEqual(ner.strip_suffix("Alice – speaker"), "Alice")

    def test_parenthetical_stripped(self):
        self.assertEqual(ner.strip_suffix("Bob (team lead)"), "Bob")

    def test_punctuation_and_apostrophes_removed(self):
        self.assertEqual(ner.strip_suffix("Ann'*"), "Ann")

    def test_trailing_eg_junk_stripped(self):
        self.assertEqual(ner.strip_suffix("Tom e.g."), "Tom")

    def test_leading_eg_junk_stripped(self):
        self.assertEqual(ner.strip_suffix("e.g. Tom"), "Tom")

    def test_time_of_day_fragments_stripped(self):
        self.assertEqual(ner.strip_suffix("Joe 14:30"), "Joe")
        self.assertEqual(ner.strip_suffix("Ana 12.03.2024"), "Ana")
        self.assertEqual(ner.strip_suffix("Ben 2023"), "Ben")

    def test_whitespace_and_debris_trimmed(self):
        self.assertEqual(ner.strip_suffix("  Kim  "), "Kim")
        self.assertEqual(ner.strip_suffix("*Zed*"), "Zed")

    def test_all_junk_yields_empty(self):
        self.assertEqual(ner.strip_suffix("(note)"), "")


class CleanEntityTextTests(unittest.TestCase):
    def test_newlines_and_slashes_become_spaces(self):
        self.assertEqual(ner.clean_entity_text("Alice\nBob/team"), "Alice Bob team")

    def test_commas_become_spaces_and_whitespace_collapsed(self):
        self.assertEqual(ner.clean_entity_text("Alice,   Bob"), "Alice Bob")

    def test_punctuation_removed(self):
        self.assertEqual(ner.clean_entity_text('"Alice": *Bobby*'), "Alice Bobby")

    def test_leading_article_removed_case_insensitive(self):
        self.assertEqual(ner.clean_entity_text("The team"), "team")
        self.assertEqual(ner.clean_entity_text("THE Alice"), "Alice")
        self.assertEqual(ner.clean_entity_text("an Office"), "Office")

    def test_time_fragment_replaced_with_space(self):
        self.assertEqual(ner.clean_entity_text("Meeting 14:30 Room"), "Meeting Room")

    def test_empty_text_yields_empty(self):
        self.assertEqual(ner.clean_entity_text(""), "")


class HasDigitNoiseTests(unittest.TestCase):
    def test_digits_detected(self):
        self.assertTrue(ner.has_digit_noise("Room 12"))

    def test_no_digits(self):
        self.assertFalse(ner.has_digit_noise("Meeting Room"))

    def test_empty_text_has_no_noise(self):
        self.assertFalse(ner.has_digit_noise(""))


class CandidatesInLineTests(unittest.TestCase):
    def test_line_without_list_context_yields_nothing(self):
        self.assertEqual(list(ner.candidates_in_line("Alice Smith met Bob Jones")), [])

    def test_initials_line_skipped(self):
        self.assertEqual(list(ner.candidates_in_line("participants initials: J, M")), [])

    def test_semicolon_chunks_split(self):
        self.assertEqual(
            list(ner.candidates_in_line("names: John Smith; Jane Doe")),
            ["John Smith", "Jane Doe"],
        )

    def test_empty_chunk_after_trailing_semicolon_skipped(self):
        self.assertEqual(list(ner.candidates_in_line("attendees; John; Mary;")), ["John", "Mary"])

    def test_single_word_comma_parts_reversed_western_to_hu(self):
        self.assertEqual(
            list(ner.candidates_in_line("attendees; Alice, Bob; Carol, Dan")),
            ["Bob Alice", "Dan Carol"],
        )

    def test_multiword_parts_pass_through_unreversed(self):
        self.assertEqual(
            list(ner.candidates_in_line("names: John Smith, Jane Doe")),
            ["John Smith", "Jane Doe"],
        )

    def test_four_token_candidate_dropped(self):
        line = "attendees; Alice Bridget Smith Johnson; Bob Smith; Carol"
        self.assertEqual(list(ner.candidates_in_line(line)), ["Bob Smith", "Carol"])

    def test_all_noise_chunk_dropped(self):
        line = "attendees; the; John; Mary"
        self.assertEqual(list(ner.candidates_in_line(line)), ["John", "Mary"])

    def test_lowercase_without_diacritic_rejected(self):
        self.assertEqual(list(ner.candidates_in_line("attendees; alice, bob")), [])

    def test_diacritic_satisfies_the_case_check(self):
        self.assertEqual(
            list(ner.candidates_in_line("attendees; tamás kovács; jános")),
            ["tamás kovács", "jános"],
        )

    def test_fewer_than_two_candidates_yields_nothing(self):
        self.assertEqual(list(ner.candidates_in_line("attendees; Alice")), [])


class ToRecordTests(unittest.TestCase):
    def test_record_schema(self):
        rec = ner.to_record({"Tamas", "Tamás"}, 5, "Person")
        self.assertEqual(
            rec,
            {
                "type": "Person",
                "display": "Tamás",
                "variants": ["Tamas", "Tamás"],
                "count": 5,
            },
        )

    def test_diacritic_preferred_display(self):
        rec = ner.to_record({"Tamas Kovacs", "Tamás Kovács"}, 2, "Person")
        self.assertEqual(rec["display"], "Tamás Kovács")

    def test_allcaps_display_penalised(self):
        rec = ner.to_record({"ALICE", "Alice"}, 1, "Person")
        self.assertEqual(rec["display"], "Alice")

    def test_most_frequent_variant_wins(self):
        rec = ner.to_record(["Bob", "Bob", "Rob"], 3, "Person")
        self.assertEqual(rec["display"], "Bob")

    def test_variants_sorted(self):
        rec = ner.to_record({"Zed", "Alice"}, 1, "Person")
        self.assertEqual(rec["variants"], ["Alice", "Zed"])


class IterPersonsTests(unittest.TestCase):
    def test_variants_bucket_under_one_key_with_summed_count(self):
        records = ner.iter_persons(["attendees; Tamás Kovács, Tamas Kovacs"])
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["type"], "Person")
        self.assertEqual(rec["display"], "Tamás Kovács")
        self.assertEqual(rec["variants"], ["Tamas Kovacs", "Tamás Kovács"])
        self.assertEqual(rec["count"], 2)

    def test_counts_accumulate_across_texts(self):
        line = "attendees; Alice, Bob; Carol, Dan"
        records = ner.iter_persons([line, line])
        self.assertEqual(sorted(r["display"] for r in records), ["Bob Alice", "Dan Carol"])
        self.assertEqual(sorted(r["count"] for r in records), [2, 2])

    def test_distinct_people_stay_separate(self):
        records = ner.iter_persons(["attendees; Alice, Bob; Carol, Dan"])
        self.assertEqual(len(records), 2)

    def test_multiline_text_processed_line_by_line(self):
        text = "attendees; John; Mary\nnames: Peter, Paul"
        records = ner.iter_persons([text])
        self.assertEqual(sorted(r["display"] for r in records), ["John", "Mary", "Paul", "Peter"])
        self.assertEqual(sorted(r["count"] for r in records), [1, 1, 1, 1])

    def test_text_without_list_context_lines_yields_no_records(self):
        self.assertEqual(ner.iter_persons(["the weather was nice today"]), [])

    def test_empty_input_yields_no_records(self):
        self.assertEqual(ner.iter_persons([]), [])


class MergePeopleTests(unittest.TestCase):
    def test_person_variants_merged_and_counts_summed(self):
        groups = [
            {"type": "Person", "display": "Tamas Kovacs", "variants": ["Tamas Kovacs"], "count": 1},
            {"type": "Person", "display": "Tamás Kovács", "variants": ["Tamás Kovács"], "count": 2},
        ]
        merged = ner.merge_people(groups)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["type"], "Person")
        self.assertEqual(merged[0]["display"], "Tamás Kovács")
        self.assertEqual(merged[0]["variants"], ["Tamas Kovacs", "Tamás Kovács"])
        self.assertEqual(merged[0]["count"], 3)

    def test_distinct_people_not_merged(self):
        groups = [
            {"type": "Person", "display": "Alice Smith", "variants": ["Alice Smith"], "count": 1},
            {"type": "Person", "display": "Bob Jones", "variants": ["Bob Jones"], "count": 1},
        ]
        self.assertEqual(len(ner.merge_people(groups)), 2)

    def test_non_person_groups_skipped(self):
        groups = [{"type": "Org", "display": "Acme", "variants": ["Acme"], "count": 5}]
        self.assertEqual(ner.merge_people(groups), [])

    def test_group_without_name_tokens_skipped(self):
        groups = [{"type": "Person", "display": "The", "variants": ["The"], "count": 1}]
        self.assertEqual(ner.merge_people(groups), [])

    def test_empty_groups_yields_no_records(self):
        self.assertEqual(ner.merge_people([]), [])


class KeepOrglocTests(unittest.TestCase):
    def test_short_display_dropped(self):
        self.assertFalse(ner.keep_orgloc({"display": ""}))
        self.assertFalse(ner.keep_orgloc({"display": "A"}))

    def test_single_noise_token_dropped(self):
        self.assertFalse(ner.keep_orgloc({"display": "UI"}))
        self.assertFalse(ner.keep_orgloc({"display": "bar"}))

    def test_real_org_display_kept(self):
        self.assertTrue(ner.keep_orgloc({"display": "Acme"}))
        self.assertTrue(ner.keep_orgloc({"display": "Acme Corp"}))

    def test_noise_token_with_companion_kept(self):
        self.assertTrue(ner.keep_orgloc({"display": "UI Team"}))


class KeepPersonTests(unittest.TestCase):
    def test_real_person_kept(self):
        self.assertTrue(ner.keep_person({"display": "Tamás Kovács"}))

    def test_noise_only_display_dropped(self):
        self.assertFalse(ner.keep_person({"display": "Microsoft Teams"}))

    def test_noise_mixed_with_non_name_dropped(self):
        self.assertFalse(ner.keep_person({"display": "The Office"}))

    def test_digit_only_display_dropped(self):
        self.assertFalse(ner.keep_person({"display": "123 456"}))

    def test_partial_noise_kept_when_real_token_remains(self):
        self.assertTrue(ner.keep_person({"display": "Teams Alice"}))

    def test_empty_display_dropped(self):
        self.assertFalse(ner.keep_person({"display": ""}))


class LoadAnswersTests(unittest.TestCase):
    """``ner.load_answers`` (the consolidated io_util reader) on tempfile JSONL."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ner-load-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)

    def _write(self, name, content):
        path = self.tmp / name
        path.write_text(content, encoding="utf-8")
        return path

    def test_dict_output_answer_yielded(self):
        path = self._write("a.jsonl", json.dumps({"output": {"answer": "hello"}}) + "\n")
        self.assertEqual(list(ner.load_answers(path)), ["hello"])

    def test_plain_string_output_yielded(self):
        path = self._write("b.jsonl", json.dumps({"output": "hello"}) + "\n")
        self.assertEqual(list(ner.load_answers(path)), ["hello"])

    def test_malformed_and_blank_lines_skipped(self):
        content = "\n".join(
            [
                "not json at all",
                "",
                json.dumps({"output": {"answer": "ok"}}),
                '{"output": {}}',
                json.dumps({"other": 1}),
                json.dumps({"output": ""}),
            ]
        )
        path = self._write("c.jsonl", content + "\n")
        self.assertEqual(list(ner.load_answers(path)), ["ok"])

    def test_empty_file_yields_nothing(self):
        path = self._write("d.jsonl", "")
        self.assertEqual(list(ner.load_answers(path)), [])


if __name__ == "__main__":
    unittest.main()

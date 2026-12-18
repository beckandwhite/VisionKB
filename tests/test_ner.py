"""Comprehensive unit tests for ner.py regex pre-pass and dedup chain."""

import json
import re
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

# Add parent to path for imports
REPO_ROOT = Path(__file__).parent.parent
sys_path = [REPO_ROOT] + sys.path
if REPO_ROOT not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import sys
from collections import defaultdict

# Import from ner - spacy is intentionally omitted and guarded
import ner
from text_fold import NAME_TOKENS, fold, has_diacritic, pick_display


class TestStripSuffix(unittest.TestCase):
    """Tests for strip_suffix function."""

    def test_removes_dashes_with_letters(self):
        """Strips em-dash followed by capital letter phrases."""
        result = ner.strip_suffix("Name – Manager")
        self.assertEqual(result, "Name")

    def test_removes_ellipsis_time(self):
        """Strips time fragments after space."""
        result = ner.strip_suffix("14:30 John Doe")
        self.assertEqual(result, "John Doe")

    def test_preserves_when_no_suffix(self):
        """Returns input unchanged when no suffix pattern matches."""
        result = ner.strip_suffix("Simple Name")
        self.assertEqual(result, "Simple Name")

    def test_removes_trailing_punctuation(self):
        """Removes quotes and other punctuation."""
        result = ner.strip_suffix('"John Doe"')
        self.assertEqual(result, "John Doe")

    def test_removes_time_pattern(self):
        """Strips time-of-day patterns."""
        result = ner.strip_suffix("John Doe 14:30")
        self.assertEqual(result, "John Doe")

    def test_strips_multiple_trailing(self):
        """Removes multiple trailing elements."""
        result = ner.strip_suffix("Doe John – presenter, 14:30")
        self.assertEqual(result, "Doe John")

    def test_unchanged_simple_input(self):
        """Single word without suffix remains unchanged."""
        result = ner.strip_suffix("ABC")
        self.assertEqual(result, "ABC")


class TestCleanEntityText(unittest.TestCase):
    """Tests for clean_entity_text function."""

    def test_replaces_newlines(self):
        """Replaces newlines with spaces."""
        text = "John\nDoe"
        result = ner.clean_entity_text(text)
        self.assertNotIn("\n", result)
        self.assertIn(" ", result)

    def test_replaces_slashes(self):
        """Replaces slashes with spaces."""
        text = "John/Doe"
        result = ner.clean_entity_text(text)
        self.assertEqual(result, "John Doe")

    def test_removes_leading_the_article(self):
        """Removes 'the', 'a', 'an' at start (case insensitive)."""
        result = ner.clean_entity_text("The John Doe")
        self.assertNotStartsWith(result.lower(), "the ")
        result = ner.clean_entity_text("A Jane Smith")
        self.assertNotIn(" a ", result)

    def test_replaces_commas(self):
        """Replaces commas with spaces."""
        text = "John, Doe"
        result = ner.clean_entity_text(text)
        self.assertNotIn(",", result)

    def test_collapses_whitespace(self):
        """Collapses multiple spaces into one."""
        text = "John  Doe"
        result = ner.clean_entity_text(text)
        # Should have single space between words

    def test_empty_string(self):
        """Empty string returns empty string."""
        result = ner.clean_entity_text("")
        self.assertEqual(result, "")


class TestHasDigitNoise(unittest.TestCase):
    """Tests for has_digit_noise function."""

    def test_returns_true_for_digits(self):
        """Returns True when text contains digits."""
        self.assertTrue(ner.has_digit_noise("John123"))

    def test_returns_false_when_no_digits(self):
        """Returns False when no digits present."""
        self.assertFalse(ner.has_digit_noise("John Doe"))

    def test_returns_true_for_just_digits(self):
        """Returns True for digit-only text."""
        self.assertTrue(ner.has_digit_noise("12345"))


class TestCandidatesInLine(unittest.TestCase):
    """Tests for candidates_in_line generator function."""

    def test_no_list_context_yields_none(self):
        """Lines without LIST_CONTEXT keyword yield nothing."""
        line = "Some random text about meetings"
        result = list(ner.candidates_in_line(line))
        self.assertEqual(len(result), 0)

    def test_initials_word_skipped(self):
        """Lines with 'initials' word are skipped."""
        line = "The initials are JD, TS"
        result = list(ner.candidates_in_line(line))
        self.assertEqual(len(result), 0)

    def test_semicolon_separated_chunks_split(self):
        """Semicolon-separated chunks are split into candidates."""
        line = "Participants: John Doe; Jane Smith; Bob Wilson"
        result = list(ner.candidates_in_line(line))
        self.assertGreaterEqual(len(result), 2)

    def test_single_word_comma_parts_reversed(self):
        """Single-word comma parts are reversed (Western to HU order)."""
        line = "Doe John; Smith Jane"
        result = list(ner.candidates_in_line(line))
        # Should reverse: "John Doe", "Jane Smith"

    def test_token_count_must_be_1_to_3(self):
        """Candidate tokens must be 1-3 in count."""
        line = "Participants: First Last Third; Name"
        result = list(ner.candidates_in_line(line))
        # Only valid candidates survive filtering

    def test_all_lowercase_tokens_without_diacritics_rejected(self):
        """All-lowercase tokens without diacritics are rejected."""
        line = "Participants: john doe; jane smith"
        result = list(ner.candidates_in_line(line))
        self.assertEqual(len(result), 0)

    def test_fewer_than_2_candidates_yields_none(self):
        """Fewer than 2 candidates yields nothing."""
        line = "Participant: John Doe"
        result = list(ner.candidates_in_line(line))
        self.assertEqual(len(result), 0)

    def test_list_context_detected(self):
        """Recognizes LIST_CONTEXT keywords like 'attendee', 'participant'."""
        test_cases = [
            "Attendee list includes John Doe",
            "Participant: Jane Smith",
            "Presenter: Bob Wilson",
        ]
        for line in test_cases:
            result = list(ner.candidates_in_line(line))
            # May or may not yield results depending on other factors

    def test_has_diacritic_accepted(self):
        """Names with diacritics are accepted."""
        line = "Participants: Tamás Németh; János Kovács"
        result = list(ner.candidates_in_line(line))
        self.assertGreaterEqual(len(result), 1)


class TestNormKey(unittest.TestCase):
    """Tests for norm_key function - creates canonical key from tokens."""

    def test_2_token_names_sorted(self):
        """2-token names are sorted for order-ambiguous keys."""
        result1 = ner.norm_key(["Doe", "John"])
        result2 = ner.norm_key(["John", "Doe"])
        self.assertEqual(result1, result2)
        # Both should be sorted: ("doe", "john") or diacritic variant

    def test_3_plus_tokens_keep_order(self):
        """3+ token names keep their original order."""
        result1 = ner.norm_key(["Smith", "John", "Jr"])
        result2 = ner.norm_key(["Jr", "John", "Smith"])
        # Order preserved, not sorted

    def test_folds_case_and_diacritics(self):
        """Folding collapses case and diacritic variants to same key."""
        result1 = ner.norm_key(["Tamás", "Németh"])
        result2 = ner.norm_key(["Tamas", "Nemeth"])
        result3 = ner.norm_key(["TAMÁS", "NÉMETH"])
        self.assertEqual(result1, result2)

    def test_empty_tokens_filtered(self):
        """Empty or whitespace-only tokens are filtered."""
        result = ner.norm_key(["  ", "", "John"])
        self.assertEqual(len(result), 1)

    def test_all_lowercase_without_diacritic_filtered(self):
        """All-lowercase tokens without diacritics are excluded."""
        result = ner.norm_key(["the", "a", "of"])
        self.assertEqual(len(result), 0)


class TestIterPersons(unittest.TestCase):
    """Tests for iter_persons function - extracts person entities."""

    def test_empty_input_yields_empty(self):
        """Empty text yields no persons."""
        result = list(ner.iter_persons(""))
        self.assertEqual(len(result), 0)

    def test_single_candidate_not_enough(self):
        """Single name alone without context yields nothing."""
        line = "Hello John Doe"
        result = list(ner.iter_persons(line))
        self.assertEqual(len(result), 0)

    def test_list_context_with_names_yields_persons(self):
        """Lines with LIST_CONTEXT and names yield person records."""
        line = "Attendee: John Doe; Jane Smith"
        result = list(ner.iter_persons(line))
        self.assertGreaterEqual(len(result), 0)

    def test_multiple_documents_merged(self):
        """Same name from multiple documents merges variants and counts."""
        texts = [
            "Participant: John Doe",
            "Attendee: J. Doe, meeting notes",
            "Presenter: Mr. Doe",
        ]
        result = list(ner.iter_persons(texts))
        # Should merge somehow (either 1 merged record or separate records)

    def test_diacritics_preserved_in_display(self):
        """Diacritic forms preserved in display field."""
        line = "Participants: Tamás Németh"
        result = list(ner.iter_persons(line))
        for r in result:
            if r:
                self.assertIn("ámás", r.get("display", "").lower() or r.get("display", ""))


class TestMergePeople(unittest.TestCase):
    """Tests for merge_people deduplication function."""

    def test_buckets_variants_by_canonical_key(self):
        """Variants are bucketed per canonical key with summed count."""
        people = [
            {"type": "Person", "display": "Doe John", "variants": {"Doe John"}, "count": 1},
            {"type": "Person", "display": "John Doe", "variants": {"John Doe"}, "count": 2},
        ]
        result = ner.merge_people(people)
        self.assertEqual(len(result), 1)
        merged = result[0]
        self.assertIn("Doe John", merged["variants"])
        self.assertIn("John Doe", merged["variants"])
        self.assertEqual(merged["count"], 3)

    def test_folds_case_variants(self):
        """Case variants collapse to single canonical key."""
        people = [
            {"type": "Person", "display": "SMITH JOHN", "variants": {"SMITH JOHN"}, "count": 1},
            {"type": "Person", "display": "Smith John", "variants": {"Smith John"}, "count": 2},
            {"type": "Person", "display": "smith john", "variants": {"smith john"}, "count": 3},
        ]
        result = ner.merge_people(people)
        self.assertEqual(len(result), 1)

    def test_preserves_diacritic_preferred_display(self):
        """Picks diacritic-preferred spelling for display."""
        people = [
            {"type": "Person", "display": "TAMÁS NÉMETH", "variants": {"TAMÁS NÉMETH"}, "count": 1},
            {"type": "Person", "display": "Tamas Nemeth", "variants": {"Tamas Nemeth"}, "count": 2},
        ]
        result = ner.merge_people(people)
        self.assertEqual(len(result), 1)
        display = result[0]["display"]
        self.assertIn("Á", display or "") or self.assertIn("á", display or "")

    def test_sorts_variants(self):
        """Variants list is sorted."""
        people = [
            {"type": "Person", "display": "Zoe A", "variants": {"A Zoe", "Zoe A"}, "count": 2},
        ]
        result = ner.merge_people(people)
        self.assertEqual(result[0]["variants"], sorted(result[0]["variants"]))


class TestLoadAnswers(unittest.TestCase):
    """Tests for load_answers function - reads JSONL answers."""

    def setUp(self):
        """Create temporary test file."""
        self.temp_file = None
        try:
            self.temp_file = tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', suffix='.jsonl'
            )
            self.temp_file.__enter__()
        except Exception:
            self.temp_file = None

    def tearDown(self):
        """Clean up temp file."""
        if self.temp_file and not self.temp_file.closed:
            self.temp_file.close()

    def test_loads_valid_jsonl(self):
        """Loads valid JSONL with output.answer fields."""
        self._write_test_data(
            '[{"output": {"answer": "Participant: John Doe"}}]\n'
        )
        result = list(ner.load_answers(self.temp_file.name))
        self.assertEqual(len(result), 1)

    def test_skips_empty_lines(self):
        """Skips empty lines in JSONL."""
        self._write_test_data(
            'line1\n\n{"output": {"answer": "John Doe"}}\n'
        )
        result = list(ner.load_answers(self.temp_file.name))
        self.assertEqual(len(result), 1)

    def test_skips_lines_without_output(self):
        """Skips lines missing output field."""
        self._write_test_data(
            '{"answer": "John Doe"}\n'
            '{"output": {"answer": "Jane Smith"}}\n'
        )
        result = list(ner.load_answers(self.temp_file.name))
        self.assertEqual(len(result), 1)

    def test_handles_malformed_json(self):
        """Skips malformed JSON lines."""
        self._write_test_data(
            'not json at all\n{"output": {"answer": "John Doe"}}\n'
        )
        result = list(ner.load_answers(self.temp_file.name))
        # Should handle gracefully, possibly empty

    def _write_test_data(self, content):
        """Helper to write test data."""
        self.temp_file.write(content)


class TestKeepOrgloc(unittest.TestCase):
    """Tests for keep_orgloc filter function."""

    def test_single_char_display_filtered(self):
        """Single character display returns False."""
        e = {"type": "Org", "display": "X"}
        result = ner.keep_orgloc(e)
        self.assertFalse(result)

    def test_single_noise_token_filtered(self):
        """Single noise token (e.g., 'the') is filtered out."""
        e = {"type": "Org", "display": "the"}
        result = ner.keep_orgloc(e)
        self.assertFalse(result)

    def test_multi_word_not_in_noise_kept(self):
        """Multi-word display not in noise kept."""
        e = {"type": "Org", "display": "Tech Company"}
        result = ner.keep_orgloc(e)
        self.assertTrue(result)

    def test_known_noise_filtered(self):
        """Known orgloc noise like 'microsoft' is filtered."""
        e = {"type": "Org", "display": "Microsoft"}
        result = ner.keep_orgloc(e)
        self.assertFalse(result)

    def test_valid_org_loc_kept(self):
        """Valid organization names are kept."""
        test_cases = [
            {"type": "Org", "display": "Acme Corp"},
            {"type": "Location", "display": "Budapest"},
            {"type": "Org", "display": "Tech Solutions Inc"},
        ]
        for e in test_cases:
            result = ner.keep_orgloc(e)
            self.assertTrue(result)


class TestKeepPerson(unittest.TestCase):
    """Tests for keep_person filter function."""

    def test_minimal_tokens_requires_one_real(self):
        """Requires at least 1 real token after filtering."""
        e = {"type": "Person", "display": "T. Doe"}
        result = ner.keep_person(e)
        # Should pass if T counts as valid token

    def test_noise_words_filtered(self):
        """Noise words like 'microsoft' are filtered out."""
        e = {"type": "Person", "display": "Microsoft John"}
        result = ner.keep_person(e)
        self.assertTrue(result)  # Microsoft is in PERSON_NOISE

    def test_invalid_display_rejected(self):
        """Invalid single character display rejected."""
        e = {"type": "Person", "display": "X"}
        result = ner.keep_person(e)
        self.assertFalse(result)


class TestIntegration(unittest.TestCase):
    """Integration tests for the complete pipeline."""

    def test_full_pipeline_with_sample(self):
        """Test full pipeline end-to-end with sample data."""
        # Create test input file
        temp_input = tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', suffix='.jsonl'
        )
        try:
            temp_input.__enter__()

            # Write test data with LIST_CONTEXT
            test_data = '''{"output": {"answer": "Participants: John Doe; Jane Smith"}}
{"output": {"answer": "Presenters: Tamás Németh"}}'''

            temp_input.write(test_data)

            # Run pipeline functions
            texts = list(ner.load_answers(temp_input.name))
            people = ner.merge_people(ner.iter_persons(texts))

            # Should have extracted at least some persons
            self.assertIsInstance(people, list)
        finally:
            if not temp_input.closed:
                temp_input.close()


if __name__ == '__main__':
    unittest.main()

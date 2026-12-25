"""Behavioural coverage for work2 -- the per-picture OCR extractor (issue #171).

``work2`` sends one picture to Ollama's vision endpoint and normalises the
model's answer into a stable ``{"text": [...]}`` envelope: every element is
coerced with ``str()``, a scalar answer becomes a one-element list, and a
missing or non-object answer becomes an empty list -- so downstream consumers
(tracker, viewdata, frontend) never see the response shape change under them.

The suite is fully hermetic: only ``work_common.vision_request`` is mocked (the
network boundary), while the real ``parse_json_response`` and ``result_record``
run, so every assertion checks the observable payload. No Pillow, no spaCy, no
Docker and no reachable Ollama are needed.

Covered:
    * text-list normalisation -- order kept, non-string elements coerced to
      strings, an empty list stays empty.
    * scalar text -- wrapped into a one-element string list.
    * missing ``text`` and non-object JSON answers -- an empty list, never a
      crash and never invented text.
    * prompt pass-through -- the default ``DEFAULT_PROMPT`` and a custom
      ``work2_prompt`` reach ``vision_request`` with the exact source key and
      config object.
    * error envelopes -- malformed model JSON and a failing vision request
      return ``{"source_key": ..., "output": {"error": ...}}`` instead of
      letting the exception escape the handler.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import work2  # noqa: E402
import work_common  # noqa: E402


class Work2RunTestCase(unittest.TestCase):
    """Shared scaffolding: the source/config pair and the mocked vision call."""

    def setUp(self):
        self.source = {"source_key": "/src/photo.heic"}
        self.config = {"ollama_base": "http://ollama:11434", "vision_model": "llava"}

    def _run(self, response, config=None):
        """Call ``work2.run`` with ``vision_request`` mocked to return *response*.

        Returns ``(result, vision_mock)`` so a test can assert on both the
        observable envelope and the exact arguments the handler sent.
        """
        config = self.config if config is None else config
        with mock.patch.object(work_common, "vision_request", return_value=response) as vision:
            result = work2.run(self.source, config)
        return result, vision


# --------------------------------------------------------------------------- #
# Text-list normalisation -- the happy path and its coercion/empty edges.
# --------------------------------------------------------------------------- #
class TestTextListNormalization(Work2RunTestCase):
    def test_string_list_is_returned_under_the_exact_source_key(self):
        result, _vision = self._run('{"text": ["first line", "second line"]}')
        self.assertEqual(
            result,
            {
                "source_key": "/src/photo.heic",
                "output": {"text": ["first line", "second line"]},
            },
        )

    def test_non_string_elements_are_coerced_to_strings(self):
        # str(7) == "7" and str(None) == "None": the coercion is plain str(),
        # applied element-wise, with the order preserved.
        result, _vision = self._run('{"text": ["hello", 7, null]}')
        self.assertEqual(result["output"]["text"], ["hello", "7", "None"])

    def test_empty_text_list_stays_empty(self):
        result, _vision = self._run('{"text": []}')
        self.assertEqual(result["output"], {"text": []})


# --------------------------------------------------------------------------- #
# Scalar / missing / non-object answers -- the normalisation fallbacks.
# --------------------------------------------------------------------------- #
class TestScalarAndDegradedAnswers(Work2RunTestCase):
    def test_scalar_text_is_wrapped_in_a_one_element_string_list(self):
        cases = (
            ("string scalar", '{"text": "hello"}', ["hello"]),
            ("number scalar", '{"text": 7}', ["7"]),
        )
        for name, response, expected in cases:
            with self.subTest(case=name):
                result, _vision = self._run(response)
                self.assertEqual(result["output"], {"text": expected})

    def test_missing_text_key_yields_an_empty_list(self):
        result, _vision = self._run("{}")
        self.assertEqual(result["output"], {"text": []})

    def test_non_object_json_answer_yields_an_empty_list(self):
        # A model that answers with a bare array/string/number instead of an
        # object must not crash or invent text: the text list comes back empty.
        cases = (
            ("json array", "[1, 2, 3]"),
            ("json string", '"just some text"'),
            ("json number", "42"),
        )
        for name, response in cases:
            with self.subTest(case=name):
                result, _vision = self._run(response)
                self.assertEqual(result["output"], {"text": []})


# --------------------------------------------------------------------------- #
# Prompt pass-through -- what the handler sends to the vision boundary.
# --------------------------------------------------------------------------- #
class TestPromptPassThrough(Work2RunTestCase):
    def test_default_prompt_is_passed_with_source_key_and_config(self):
        _result, vision = self._run('{"text": ["ok"]}')
        vision.assert_called_once_with(self.source["source_key"], work2.DEFAULT_PROMPT, self.config)

    def test_custom_work2_prompt_is_passed_through(self):
        config = dict(self.config, work2_prompt="read the receipt line by line")
        _result, vision = self._run('{"text": ["ok"]}', config=config)
        vision.assert_called_once_with(
            self.source["source_key"], "read the receipt line by line", config
        )


# --------------------------------------------------------------------------- #
# Error envelopes -- failures are recorded, never raised out of the handler.
# --------------------------------------------------------------------------- #
class TestErrorEnvelopes(Work2RunTestCase):
    def test_malformed_model_json_returns_an_error_envelope(self):
        result, _vision = self._run("not json at all")
        self.assertEqual(set(result), {"source_key", "output"})
        self.assertEqual(result["source_key"], "/src/photo.heic")
        self.assertEqual(set(result["output"]), {"error"})
        # The real json.JSONDecodeError message is stringified into the envelope.
        self.assertIn("Expecting value", result["output"]["error"])

    def test_vision_request_failure_returns_an_error_envelope(self):
        with mock.patch.object(work_common, "vision_request", side_effect=RuntimeError("offline")):
            result = work2.run(self.source, self.config)
        self.assertEqual(
            result,
            {"source_key": "/src/photo.heic", "output": {"error": "offline"}},
        )


if __name__ == "__main__":
    unittest.main()

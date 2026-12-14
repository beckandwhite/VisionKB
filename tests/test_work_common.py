"""Behavioural tests for the shared helpers in ``work_common.py`` (issue #73).

``work_common`` is the helper layer every per-source work calls: it shapes the
result envelope (``result_record``), rescues model JSON wrapped in a markdown
fence (``parse_json_response``), loads image bytes (``_load_image_bytes``,
transcoding HEIC/HEIF to JPEG), and performs the Ollama HTTP call
(``ollama_post_json`` / ``vision_request`` / ``vision_request_with_stats``).

The suite is fully hermetic -- it never touches a real Ollama or the network:
``urllib.request.urlopen`` is patched at the boundary, and the HEIC path is
driven through a mocked ``Image`` / ``_PIL_AVAILABLE`` so it runs identically
with or without ``pillow-heif`` installed (the CI ``lint`` job omits Pillow).
The pure helpers (``parse_json_response`` / ``result_record``) are tested in
isolation; the HTTP and image paths mock only their real boundaries.
"""

import base64
import json
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import work_common  # noqa: E402


def _vision_config():
    """A minimal config carrying the two keys the vision helpers read."""
    return {"ollama_base": "http://ollama:11434", "vision_model": "llava-13b"}


def _fake_http_response(body):
    """A context-manager stand-in for ``urlopen`` whose ``.read()`` yields *body*."""
    response = mock.MagicMock()
    response.read.return_value = body
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


class WorkCommonTestCase(unittest.TestCase):
    """Shared temp-dir workspace for the filesystem-touching helpers."""

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="work_common-"))
        self.addCleanup(shutil.rmtree, str(self._tmp), ignore_errors=True)


# --------------------------------------------------------------------------- #
# parse_json_response -- pure, high value: rescues fenced model JSON.
# --------------------------------------------------------------------------- #
class TestParseJsonResponse(unittest.TestCase):
    """A model may wrap JSON in a markdown fence; it must still parse."""

    def test_clean_json_object_parses(self):
        self.assertEqual(work_common.parse_json_response('{"answer": 1}'), {"answer": 1})

    def test_surrounding_whitespace_is_trimmed(self):
        self.assertEqual(
            work_common.parse_json_response('   \n\t {"a": [1, 2, 3]} \n  '),
            {"a": [1, 2, 3]},
        )

    def test_markdown_fence_variants_are_stripped(self):
        payload = {"answer": "a cat"}
        body = json.dumps(payload)
        cases = {
            "language tag + trailing fence": "```json\n" + body + "\n```",
            "language tag, no trailing fence": "```json\n" + body,
            "bare fence + trailing fence": "```\n" + body + "\n```",
            "bare fence, no trailing fence": "```\n" + body,
            "trailing whitespace/newline after fence": "```json\n" + body + "\n```\n",
            "leading whitespace around the block": "  ```json\n" + body + "\n```  ",
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                self.assertEqual(work_common.parse_json_response(text), payload)

    def test_trailing_data_after_first_object_is_ignored(self):
        self.assertEqual(
            work_common.parse_json_response('{"a": 1}\n{"b": 2}'), {"a": 1}
        )
        self.assertEqual(
            work_common.parse_json_response('{"a": 1} Hope this helps!'), {"a": 1}
        )

    def test_invalid_json_raises_json_decode_error(self):
        with self.assertRaises(json.JSONDecodeError):
            work_common.parse_json_response("not json at all")
        # A fence that unwraps to non-JSON must also fail loudly, not silently.
        with self.assertRaises(json.JSONDecodeError):
            work_common.parse_json_response("```json\n{broken\n```")


# --------------------------------------------------------------------------- #
# result_record -- pure, high value: the per-source result envelope.
# --------------------------------------------------------------------------- #
class TestResultRecord(unittest.TestCase):
    """The envelope threads source_key through and encodes success/error."""

    def test_normal_call_returns_source_key_and_output(self):
        source = {"source_key": "img/001.jpg"}
        record = work_common.result_record(source, {"answer": "a cat"})
        self.assertEqual(record, {"source_key": "img/001.jpg", "output": {"answer": "a cat"}})

    def test_source_key_is_threaded_through(self):
        source = {"source_key": "deeply/nested/path.heic", "extra": "ignored"}
        record = work_common.result_record(source, {"ok": True})
        self.assertEqual(record["source_key"], "deeply/nested/path.heic")
        self.assertNotIn("extra", record, "only source_key/output survive the envelope")

    def test_no_output_defaults_to_none(self):
        record = work_common.result_record({"source_key": "k"})
        self.assertEqual(record, {"source_key": "k", "output": None})

    def test_truthy_error_overrides_output_with_error_envelope(self):
        source = {"source_key": "k"}
        record = work_common.result_record(source, output={"answer": "ignored"}, error="boom")
        self.assertEqual(record, {"source_key": "k", "output": {"error": "boom"}})

    def test_exception_error_is_stringified(self):
        record = work_common.result_record({"source_key": "k"}, error=ValueError("bad value"))
        self.assertEqual(record["output"], {"error": "bad value"})

    def test_falsy_error_does_not_override_output(self):
        # ``if error:`` is a truthiness test -- a None/empty error must not clobber output.
        record = work_common.result_record({"source_key": "k"}, {"a": 1}, error=None)
        self.assertEqual(record, {"source_key": "k", "output": {"a": 1}})


# --------------------------------------------------------------------------- #
# _load_image_bytes -- image loading: empty guard, pass-through, HEIC transcode.
# --------------------------------------------------------------------------- #
class TestLoadImageBytes(WorkCommonTestCase):
    def test_empty_file_raises_clear_runtime_error(self):
        empty = self._tmp / "failed-download.jpg"
        empty.write_bytes(b"")
        with self.assertRaises(RuntimeError) as ctx:
            work_common._load_image_bytes(str(empty))
        message = str(ctx.exception)
        self.assertIn("empty (0 bytes)", message)
        self.assertIn("iCloud", message)

    def test_non_heic_file_is_passed_through_unchanged(self):
        original = b"\x89PNG\r\n\x1a\nraw-image-bytes-unchanged"
        path = self._tmp / "photo.jpg"
        path.write_bytes(original)
        self.assertEqual(work_common._load_image_bytes(str(path)), original)

    def test_heic_without_pillow_raises_clear_error(self):
        for ext in (".heic", ".heif"):
            with self.subTest(ext=ext):
                path = self._tmp / f"photo{ext}"
                # Non-empty: the empty-file guard must be the reason it fails,
                # NOT the "empty (0 bytes)" branch.
                path.write_bytes(b"non-empty-so-empty-guard-passes")
                with (
                    mock.patch.object(work_common, "_PIL_AVAILABLE", False),
                    self.assertRaises(RuntimeError) as ctx,
                ):
                    work_common._load_image_bytes(str(path))
                self.assertIn("install pillow-heif", str(ctx.exception))

    def test_heic_success_transcodes_to_jpeg_bytes(self):
        heic = self._tmp / "photo.heic"
        heic.write_bytes(b"fake-heic-container-bytes")
        jpeg_bytes = b"\xff\xd8\xff\xe0JFIF\x00\x01real-jpeg\xff\xd9"

        fake_image = mock.MagicMock()
        transcoded = fake_image.open.return_value.convert.return_value

        def _save(buffer, *args, **kwargs):
            buffer.write(jpeg_bytes)

        transcoded.save.side_effect = _save
        with (
            mock.patch.object(work_common, "_PIL_AVAILABLE", True),
            mock.patch.object(work_common, "Image", fake_image, create=True),
        ):
            data = work_common._load_image_bytes(str(heic))
        # The transcode wrote real JPEG bytes into the in-memory buffer.
        self.assertEqual(data, jpeg_bytes)
        self.assertTrue(data.startswith(b"\xff\xd8"), "must return JPEG (SOI marker)")
        # The transcode used the intended JPEG settings.
        self.assertEqual(transcoded.save.call_args.kwargs, {"format": "JPEG", "quality": 92})
        fake_image.open.assert_called_once_with(str(heic))

    def test_heic_decode_failure_reraises_as_runtime_error(self):
        broken = self._tmp / "broken.heic"
        broken.write_bytes(b"corrupt-heic")
        fake_image = mock.MagicMock()
        fake_image.open.side_effect = ValueError("unsupported image type: no header")
        with (
            mock.patch.object(work_common, "_PIL_AVAILABLE", True),
            mock.patch.object(work_common, "Image", fake_image, create=True),
            self.assertRaises(RuntimeError) as ctx,
        ):
            work_common._load_image_bytes(str(broken))
        message = str(ctx.exception)
        self.assertIn("HEIC conversion failed", message)
        self.assertIn("unsupported image type", message)
        # The original cause is preserved for tracebacks.
        self.assertIsInstance(ctx.exception.__cause__, ValueError)


# --------------------------------------------------------------------------- #
# ollama_post_json -- the HTTP boundary: success decodes, failure wraps.
# --------------------------------------------------------------------------- #
class TestOllamaPostJson(unittest.TestCase):
    def test_success_returns_decoded_json(self):
        body = json.dumps({"ok": True, "count": 3}).encode("utf-8")
        with mock.patch.object(
            work_common.urllib.request, "urlopen", return_value=_fake_http_response(body)
        ):
            result = work_common.ollama_post_json("http://ollama", "/api/tags", {"x": 1})
        self.assertEqual(result, {"ok": True, "count": 3})

    def test_request_targets_full_url_and_carries_payload_and_timeout(self):
        with mock.patch.object(
            work_common.urllib.request,
            "urlopen",
            return_value=_fake_http_response(b"{}"),
        ) as up:
            work_common.ollama_post_json(
                "http://ollama:11434",
                "/api/generate",
                {"model": "llava"},
                timeout=5,
            )
        up.assert_called_once()
        request, call_kwargs = up.call_args.args[0], up.call_args.kwargs
        self.assertEqual(request.full_url, "http://ollama:11434/api/generate")
        self.assertEqual(json.loads(request.data.decode("utf-8")), {"model": "llava"})
        self.assertEqual(request.get_method(), "POST")
        # Header key casing/where-it-stored changed across Python versions, so
        # look it up case-insensitively via the aggregated header_items().
        headers = {k.lower(): v for k, v in request.header_items()}
        self.assertEqual(headers.get("content-type"), "application/json")
        self.assertEqual(call_kwargs.get("timeout"), 5)

    def test_default_timeout_is_passed_through(self):
        with mock.patch.object(
            work_common.urllib.request,
            "urlopen",
            return_value=_fake_http_response(b"{}"),
        ) as up:
            work_common.ollama_post_json("http://ollama", "/api/tags", {})
        self.assertEqual(up.call_args.kwargs.get("timeout"), 180)

    def test_connection_failures_are_wrapped_as_runtime_error(self):
        for exc in (
            urllib.error.URLError("opentimeout"),
            OSError("connection reset by peer"),
            ConnectionError("connection refused"),
        ):
            with self.subTest(failure=type(exc).__name__):
                with (
                    mock.patch.object(work_common.urllib.request, "urlopen", side_effect=exc),
                    self.assertRaises(RuntimeError) as ctx,
                ):
                    work_common.ollama_post_json("http://ollama", "/api/generate", {})
                message = str(ctx.exception)
                # The endpoint is named so an operator can tell which call failed.
                self.assertIn("/api/generate", message)
                self.assertIn("failed", message)
                self.assertIsInstance(ctx.exception.__cause__, type(exc))


# --------------------------------------------------------------------------- #
# vision_request -- one image to Ollama; guards a missing "response".
# --------------------------------------------------------------------------- #
class TestVisionRequest(WorkCommonTestCase):
    def test_happy_path_returns_stripped_response_and_builds_payload(self):
        image = self._tmp / "photo.jpg"
        image.write_bytes(b"raw-image-bytes")
        config = _vision_config()
        body = json.dumps({"response": "  a cat on a mat  "}).encode("utf-8")
        with mock.patch.object(
            work_common.urllib.request, "urlopen", return_value=_fake_http_response(body)
        ) as up:
            result = work_common.vision_request(str(image), "describe the image", config)
        # The response is stripped before being handed back.
        self.assertEqual(result, "a cat on a mat")
        # The request that was actually sent carried the right envelope.
        request = up.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["model"], config["vision_model"])
        self.assertEqual(payload["prompt"], "describe the image")
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["images"], [base64.b64encode(b"raw-image-bytes").decode("ascii")])
        self.assertTrue(request.full_url.endswith("/api/generate"))

    def test_missing_response_raises_runtime_error(self):
        config = _vision_config()
        # A missing key (defaults to "") and an empty string are both falsy
        # BEFORE the .strip(), so both trip the "no response" guard.
        for response in ({}, {"response": ""}):
            with self.subTest(response=response):
                with (
                    mock.patch.object(work_common, "_load_image_bytes", return_value=b"IMG"),
                    mock.patch.object(work_common, "ollama_post_json", return_value=response),
                    self.assertRaises(RuntimeError) as ctx,
                ):
                    work_common.vision_request("photo.jpg", "p", config)
                self.assertIn("vision returned no response", str(ctx.exception))


# --------------------------------------------------------------------------- #
# vision_request_with_stats -- like vision_request but with throughput stats.
# --------------------------------------------------------------------------- #
class TestVisionRequestWithStats(WorkCommonTestCase):
    def _call(self, response):
        """Drive the helper with a canned ollama response, no network."""
        config = _vision_config()
        with (
            mock.patch.object(work_common, "_load_image_bytes", return_value=b"IMG"),
            mock.patch.object(work_common, "ollama_post_json", return_value=response),
        ):
            return work_common.vision_request_with_stats("photo.jpg", "p", config)

    def test_computes_throughput_from_eval_count_and_duration(self):
        response = {
            "response": "  hi there  ",
            "eval_count": 7,
            "eval_duration": 2_000_000_000,  # 2 seconds, in ns
        }
        result, stats = self._call(response)
        self.assertEqual(result, "hi there")
        # 7 tokens / 2.0 s = 3.5 tok/s.
        self.assertEqual(stats, {"tok_per_s": 3.5, "output_tokens": 7})

    def test_zero_eval_count_yields_none_throughput(self):
        response = {"response": "hi", "eval_count": 0, "eval_duration": 500_000_000}
        result, stats = self._call(response)
        self.assertEqual(result, "hi")
        # No tokens generated -> no meaningful throughput; output_tokens stays 0.
        self.assertIsNone(stats["tok_per_s"])
        self.assertEqual(stats["output_tokens"], 0)

    def test_missing_response_raises_runtime_error(self):
        with self.assertRaises(RuntimeError) as ctx:
            self._call({})
        self.assertIn("vision returned no response", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

"""Shared Ollama and result helpers for independent picture works."""

import base64
import io
import json
import os
import urllib.error
import urllib.request

try:
    from PIL import Image

    _PIL_AVAILABLE = True
except ImportError:
    _PIL_AVAILABLE = False

# HEIC/HEIF support is an optional Pillow plugin. Its absence must not disable
# Pillow for PNG/JPEG (it used to, because both imports shared one try block).
try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    pass


# Extensions Ollama's vision loader cannot decode natively and that we
# therefore transcode to JPEG in memory before sending.
_REENCODE_EXTS = {".heic", ".heif"}


def _load_image_bytes(source_path):
    """Return sendable image bytes for one source file.

    HEIC/HEIF images are transcoded to JPEG in memory (Ollama's vision
    endpoint only decodes JPEG/PNG). Everything else is passed through
    unchanged. Empty (0-byte) files are rejected up front with a clear
    message instead of producing an opaque HTTP 400 downstream.
    """
    if os.path.getsize(source_path) == 0:
        raise RuntimeError(
            "source file is empty (0 bytes) -- likely a failed iCloud/export download"
        )

    ext = os.path.splitext(source_path)[1].lower()
    if ext in _REENCODE_EXTS:
        if not _PIL_AVAILABLE:
            raise RuntimeError("HEIC conversion failed: install pillow-heif")
        try:
            image = Image.open(source_path).convert("RGB")
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=92)
            return buffer.getvalue()
        except Exception as exc:
            raise RuntimeError(f"HEIC conversion failed: {exc}") from exc

    with open(source_path, "rb") as source:
        return source.read()


def ollama_post_json(base_url, endpoint, payload, timeout=180):
    """POST JSON to Ollama and return its decoded response."""
    request = urllib.request.Request(
        f"{base_url}{endpoint}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        # Ollama runs on a trusted LAN and the URL scheme is operator-configured;
        # this is the accepted plain-HTTP finding recorded in DECISIONS.md (#30).
        with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        raise RuntimeError(f"Ollama {endpoint} failed: {exc}") from exc


def vision_request(source_path, prompt, config):
    """Send one image to Ollama's vision endpoint."""
    encoded = base64.b64encode(_load_image_bytes(source_path)).decode("ascii")
    response = ollama_post_json(
        config["ollama_base"],
        "/api/generate",
        {
            "model": config["vision_model"],
            "prompt": prompt,
            "stream": False,
            "images": [encoded],
        },
    )
    result = response.get("response", "")
    if not result:
        raise RuntimeError("vision returned no response")
    return result.strip()


def vision_request_with_stats(source_path, prompt, config):
    """Like vision_request but also returns throughput stats dict."""
    encoded = base64.b64encode(_load_image_bytes(source_path)).decode("ascii")
    response = ollama_post_json(
        config["ollama_base"],
        "/api/generate",
        {
            "model": config["vision_model"],
            "prompt": prompt,
            "stream": False,
            "images": [encoded],
        },
    )
    result = response.get("response", "")
    if not result:
        raise RuntimeError("vision returned no response")
    eval_count = response.get("eval_count") or 0
    eval_duration_ns = response.get("eval_duration") or 0
    tok_per_s = round(eval_count / max(eval_duration_ns / 1e9, 0.001), 1) if eval_count else None
    return result.strip(), {"tok_per_s": tok_per_s, "output_tokens": eval_count}


def parse_json_response(text):
    """Parse a JSON object even when a model adds a markdown fence."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
    cleaned = cleaned.strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        # "Extra data": the model emitted a valid object followed by trailing
        # text / a second object. Keep the first object instead of failing.
        if exc.msg != "Extra data":
            raise
        value, _end = json.JSONDecoder().raw_decode(cleaned)
        return value


def result_record(source, output=None, error=None):
    """Return the minimal per-source work result envelope."""
    if error:
        output = {"error": str(error)}
    return {"source_key": source["source_key"], "output": output}

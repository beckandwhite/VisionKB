"""Work 4: generate a 320px JPEG thumbnail for each picture.

Uses Pillow (+ pillow-heif for HEIC/HEIF) instead of the former `/usr/bin/sips`
call, so thumbnails can be generated on Linux/Docker as well as macOS (issue #14).
The longest side is scaled to at most 320px, preserving aspect ratio; the output
is always a JPEG.
"""

import contextlib
import os
import sys
from pathlib import Path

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


# Longest side of every thumbnail, matching the old `sips -Z 320`.
THUMBNAIL_MAX_DIM = 320


def run(source, config):
    """Generate the thumbnail file and return whether it exists."""
    if not _PIL_AVAILABLE:
        raise RuntimeError(
            "thumbnail generation failed: Pillow is not installed in {} "
            "(run backend with the project venv: .venv/bin/python backend.py, "
            "or `pip install -r requirements.txt`)".format(sys.executable)
        )
    output_dir = config["thumbnails_dir"]
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / (Path(source["filename"]).stem + ".jpg")
    if destination.is_file():
        return True
    temporary = str(destination) + ".part"
    try:
        # Image.open is lazy; thumbnail() forces the decode. Always emit a JPEG;
        # flatten any alpha/CMYK onto a white background so PNG/HEIC with an alpha
        # channel do not composite onto black.
        with Image.open(source["source_key"]) as image:
            image.thumbnail((THUMBNAIL_MAX_DIM, THUMBNAIL_MAX_DIM))
            if image.mode != "RGB":
                image = image.convert("RGB")
            image.save(temporary, format="JPEG", quality=90)
        if os.path.isfile(temporary):
            os.replace(temporary, destination)
            return True
    except (OSError, ValueError) as exc:
        # A decode or I/O failure (corrupt/unsupported image, a missing codec, a
        # permission error, a full disk) must not be swallowed here: drop the
        # partial .part file, then re-raise carrying the real cause so it
        # survives to backend.run_task (tracker.fail_task + the stderr print)
        # instead of collapsing into a generic "thumbnail generation failed".
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise RuntimeError(
            "thumbnail generation failed for {}: {}: {}".format(
                source.get("filename", source["source_key"]), type(exc).__name__, exc
            )
        ) from exc
    with contextlib.suppress(OSError):
        os.unlink(temporary)
    return False

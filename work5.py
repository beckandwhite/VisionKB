#!/usr/bin/env python3
"""Work 5: find exact duplicate pictures and emit a datalake JSONL artifact.

This is intentionally a dataset-wide producer, not a per-source worker task.
It reads the configured picture folder and writes duplicate groups to the
selected environment's ``duplicatefinder.jsonl`` without changing the tracker.
"""

import argparse
import hashlib
import logging
import os
import uuid
from datetime import UTC, datetime

import config_loader
import io_util
import tracker

# Operational logger (stdlib `logging`, same convention as backend.py /
# frontend.py / tracker.py). Used by similarity_groups to flag a source that
# cannot be stat'ed or hashed instead of silently skipping it (issue #183): a
# skipped source makes the duplicate report incomplete, so the omission has to
# be visible to the operator rather than hidden behind a normal summary.
log = logging.getLogger("work5")


def list_images(directory, extensions):
    """Return supported source paths in stable (lexical) order."""
    return tracker.list_source_paths(directory, extensions, newest_first=False)


def hash_file(path, chunk_size=1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while True:
            chunk = source.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def similarity_groups(paths):
    """Return exact duplicate groups keyed by SHA-256.

    The tolerant scan policy is kept -- a source that cannot be stat'ed or
    hashed (image permissions, a failed network mount, or a file that vanished
    after discovery) is skipped so it never aborts the dataset-wide scan -- but
    each skip now emits one WARNING naming the source path, the failed
    operation (``stat`` or ``hash``) and the exception, so an incomplete report
    is never silent (issue #183). Readable duplicate groups are unaffected.
    """
    by_hash = {}
    for path in paths:
        operation = "stat"
        try:
            stat_result = os.stat(path)
            operation = "hash"
            digest = hash_file(path)
        except OSError as exc:
            log.warning(
                "skipping %s: %s failed (%s: %s)",
                path,
                operation,
                type(exc).__name__,
                exc,
            )
            continue
        by_hash.setdefault(digest, []).append(
            {
                "source_key": path,
                "size_bytes": stat_result.st_size,
            }
        )
    return {digest: members for digest, members in by_hash.items() if len(members) > 1}


def write_result(path, groups, source_count):
    """Atomically replace the duplicate report with one record per group."""
    run_id = uuid.uuid4().hex
    now = datetime.now(tz=UTC).isoformat()
    records = [
        {
            "run_id": run_id,
            "generated_at": now,
            "algorithm": "sha256",
            "sha256": digest,
            "source_count": source_count,
            "duplicate_count": len(members),
            "sources": members,
        }
        for digest, members in sorted(groups.items())
    ]
    io_util.atomic_write_jsonl(path, records)
    return run_id


def main():
    # Level the operational trail first, in the same timestamp+level format
    # backend.py and frontend.py use: a source skipped for an I/O failure then
    # lands on stderr as a WARNING instead of hiding inside the normal stdout
    # completion summary (issue #183). `logging` is stdlib.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Work 5: find similar pictures")
    parser.add_argument(
        "-env",
        default=config_loader.DEFAULT_ENV,
        help="environment name; omit for the default (.workspace/). "
        "An unknown name is auto-created on first run.",
    )
    parser.add_argument("--screenshot-dir", default=None)
    parser.add_argument(
        "--output", default=None, help="override the work5 duplicatefinder.jsonl path"
    )
    args = parser.parse_args()

    try:
        _env, config = config_loader.resolve_environment(args.env)
    except ValueError as exc:
        parser.error(str(exc))
    source_dir = (
        [os.path.expanduser(args.screenshot_dir)] if args.screenshot_dir else config["source_dir"]
    )
    output = args.output or str(config["env_dir"] / "duplicatefinder.jsonl")
    paths = list_images(source_dir, set(config["supported_images"]))
    groups = similarity_groups(paths)
    run_id = write_result(output, groups, len(paths))
    print(
        f"Duplicate scan {run_id}: {len(paths)} picture(s), "
        f"{len(groups)} duplicate group(s), {output}"
    )


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Generic picture work queue runner.

Each configured per-source work is independent. Analytical works append JSONL
results; file-producing works create their configured files. Dataset-wide
producers, such as work5.py, run separately.
"""

import argparse
import fcntl
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import config_loader
import tracker
import work1
import work2
import work3
import work4

ROOT = Path(__file__).resolve().parent
LOCK_NAME = ".pipeline.lock"
HANDLERS = {"work1": work1.run, "work2": work2.run, "work3": work3.run, "work4": work4.run}

# Operational logger for the pipeline runner (issue #147). Configured in main()
# with the same format frontend.py uses, so the run's progress, warnings and
# task errors land in `docker compose logs backend` -- and in local runs -- as
# levelled, time-stamped lines an operator can grep. `logging` is stdlib, so
# this adds no dependency.
log = logging.getLogger("backend")


def list_images(directory, extensions):
    """Return supported source paths, newest ``mtime`` first."""
    return tracker.list_source_paths(directory, extensions, newest_first=True)


def source_dir_warnings(directory, images):
    """Return human-readable warnings about unusable source folder(s) (issue #68).

    ``os.walk`` swallows listing errors, so a missing, unreadable or not-yet-mounted
    network share (NFS/SMB bind-mounted at ``/data/images``) otherwise looks exactly
    like an empty library: the run "completes" having processed nothing. ``images``
    is the discovery result for ``directory`` (a path string or a list of them).
    """
    dirs = [directory] if isinstance(directory, str) else list(directory)
    warnings = []
    for d in dirs:
        if not os.path.exists(d):
            warnings.append(f"Source folder {d!r} does not exist.")
        elif not os.path.isdir(d):
            warnings.append(f"Source path {d!r} is not a directory.")
        elif not os.access(d, os.R_OK | os.X_OK):
            warnings.append(f"Source folder {d!r} is not readable by this user.")
    if not images and not warnings:
        warnings.append(
            f"No supported images found under {', '.join(map(repr, dirs))}. If this is a "
            "network share (NFS/SMB), check that it is mounted and readable."
        )
    return warnings


def acquire_lock(path, wait):
    path.parent.mkdir(parents=True, exist_ok=True)
    # The handle must stay open for the caller (released via flock(LOCK_UN) +
    # close in `run`), so it cannot be wrapped in a context manager here.
    handle = open(path, "w", encoding="utf-8")  # noqa: SIM115
    flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
    try:
        fcntl.flock(handle.fileno(), flags)
    except BlockingIOError:
        handle.close()
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def work_by_name(config, name):
    return next((work for work in config.get("works", []) if work.get("name") == name), None)


def append_result(path, result):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as output:
        output.write(json.dumps(result, ensure_ascii=False) + "\n")
        output.flush()


def run_task(source, task, work, config, worker_id):
    tracker.claim_task(task, worker_id)
    started = time.monotonic()
    try:
        work_source = dict(source)
        work_source["source_key"] = task["source_key"]
        if work.get("handler") == "work4":
            success = HANDLERS["work4"](work_source, config)
            result = None
            if not success:
                raise RuntimeError("thumbnail generation failed")
        else:
            handler = HANDLERS.get(work.get("handler"))
            if handler is None:
                raise RuntimeError("unknown work handler: {}".format(work.get("handler")))
            result = handler(work_source, config)
            result_path = config["env_dir"] / work.get("result_file", f"{work['name']}.jsonl")
            append_result(result_path, result)
            if isinstance(result, dict) and result.get("output", {}).get("error"):
                raise RuntimeError(result["output"]["error"])
        tracker.finish_task(task, source.get("modified_at"))
        return True, time.monotonic() - started
    except Exception as exc:
        tracker.fail_task(task, error=exc)
        log.error("%s: %s", work["name"], exc)
        return False, time.monotonic() - started


def print_work_progress(per_source, processed_by_work, to_process_by_work, all_tracked_by_work):
    log.info("Per-work progress:")
    for name in per_source:
        done = processed_by_work.get(name, 0)
        remaining = to_process_by_work.get(name, 0)
        total = all_tracked_by_work.get(name, 0)
        log.info("%s: [%d/%d] of %d", name, done, remaining, total)


def save_progress(config, sources, tasks, count_limit, total, new_count, processed, errors, status):
    runs = tracker.build_summary(
        sources,
        tasks,
        count_limit,
        total,
        new_this_run=new_count,
        processed_this_run=processed,
        errors_this_run=errors,
        status=status,
    )
    tracker.save_tracker(config["tracker_path"], {"sources": sources, "tasks": tasks, "runs": runs})


def _ordered_pending_tasks(wanted, images):
    """Flatten ``wanted`` into execution order for ``run``'s single task loop.

    Groups the pending tasks by source once, then emits each source's tasks in
    ``images`` (discovery, newest-first) order, preserving the ``wanted``
    insertion order within a source. A path repeated in ``images`` emits its
    source's tasks only once, and a task whose source is absent from ``images``
    is skipped -- the same set the previous per-source selection executed,
    without re-scanning the whole task map for every source (issue #176).
    """
    by_source = {}
    for task in wanted:
        by_source.setdefault(task["source_key"], []).append(task)
    ordered = []
    emitted = set()
    for source_key in images:
        if source_key in emitted:
            continue
        emitted.add(source_key)
        ordered.extend(by_source.get(source_key, ()))
    return ordered


def run(args):
    _env, config = config_loader.resolve_environment(args.env, source_dir=args.screenshot_dir)
    lock = acquire_lock(config["env_dir"] / LOCK_NAME, args.wait)
    if lock is None:
        log.warning("Another pipeline run is active for %s.", args.env)
        return 0
    try:
        source_dir = (
            [os.path.expanduser(args.screenshot_dir)]
            if args.screenshot_dir
            else config["source_dir"]
        )
        images = list_images(source_dir, set(config["supported_images"]))
        for warning in source_dir_warnings(source_dir, images):
            log.warning(warning)
        payload = tracker.load_registry(config["tracker_path"])
        sources, tasks = payload["sources"], payload["tasks"]
        new_count, _total = tracker.reconcile(source_dir, set(config["supported_images"]), sources)
        per_source = [
            work["name"]
            for work in config["works"]
            if work.get("enabled", True) and work["scope"] == "per_source"
        ]
        tracker.ensure_tasks(sources, tasks, per_source)
        count_limit = config["processed_limit"] if args.count is None else args.count
        log.info(
            "Using environment: %s (pass -env ENV to select another)", args.env or ".workspace"
        )
        save_progress(
            config, sources, tasks, count_limit, len(images), new_count, 0, 0, "reconciled"
        )
        wanted = tracker.pending_tasks(sources, tasks, per_source, stale_after_s=3600)
        pending = _ordered_pending_tasks(wanted, images)
        processed_by_work = {name: 0 for name in per_source}
        to_process_by_work = {name: 0 for name in per_source}
        all_tracked_by_work = {name: 0 for name in per_source}
        wanted_names = set(per_source)
        for task in tasks.values():
            if task.get("work_name") in wanted_names:
                all_tracked_by_work[task["work_name"]] += 1
        for task in wanted:
            to_process_by_work[task["work_name"]] += 1
        worker_id = f"{os.uname().nodename}:{os.getpid()}"
        processed = errors = 0
        deadline = resolve_deadline(args.until)
        print_work_progress(per_source, processed_by_work, to_process_by_work, all_tracked_by_work)
        for task in pending:
            # Both budgets apply to every independent task, not per source: a
            # failed attempt counts toward ``count_limit`` like a finished one,
            # and a deadline crossed mid-task stops the next task of the same
            # source from starting (issue #176). Zero stays unlimited.
            if count_limit and processed >= count_limit:
                break
            if deadline and datetime.now() >= deadline:
                break
            work = work_by_name(config, task["work_name"])
            source_key = task["source_key"]
            filename = sources[source_key].get("filename", source_key)
            retry_count = task.get("retry_count", 0)
            retry_label = f" (retry #{retry_count})" if retry_count else ""
            log.info(
                "[%d/%d] %s: %s%s",
                processed + 1,
                len(wanted),
                task["work_name"],
                filename,
                retry_label,
            )
            ok, elapsed = run_task(sources[source_key], task, work, config, worker_id)
            processed += 1
            errors += int(not ok)
            save_progress(
                config,
                sources,
                tasks,
                count_limit,
                len(images),
                new_count,
                processed,
                errors,
                "running",
            )
            processed_by_work[task["work_name"]] += 1
            print_work_progress(
                per_source, processed_by_work, to_process_by_work, all_tracked_by_work
            )
            log.info("%s (%.3fs)", "error" if not ok else "ok", elapsed)
        save_progress(
            config,
            sources,
            tasks,
            count_limit,
            len(images),
            new_count,
            processed,
            errors,
            "deadline-reached" if deadline and datetime.now() >= deadline else "completed",
        )
        print_work_progress(per_source, processed_by_work, to_process_by_work, all_tracked_by_work)
        log.info("Done. %d task(s), %d error(s).", processed, errors)
        return 0
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def resolve_deadline(value):
    if not value:
        return None
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
    except (ValueError, TypeError) as exc:
        raise ValueError("--until must use HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("--until must use a valid 24-hour time")
    now = datetime.now()
    deadline = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if deadline <= now:
        deadline += timedelta(days=1)
    return deadline


def main():
    # Level the operational trail first: everything below -- progress, warnings,
    # task errors and the run summary -- gets a timestamp and a level, in the
    # same format frontend.py uses (issue #147). `logging` is stdlib.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Generic picture work queue")
    parser.add_argument(
        "-env",
        default=config_loader.DEFAULT_ENV,
        help="environment name; omit for the default (.workspace/). "
        "An unknown name is auto-created on first run.",
    )
    parser.add_argument("--count", type=int, default=None)
    parser.add_argument("--screenshot-dir", default=None)
    parser.add_argument("--until", metavar="HH:MM")
    parser.add_argument("--wait", action="store_true")
    args = parser.parse_args()
    try:
        raise SystemExit(run(args))
    except (RuntimeError, ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()

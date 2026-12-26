# Screenshot Knowledgebase

[![CI](https://github.com/beckandwhite/VisionKB/actions/workflows/ci.yml/badge.svg)](https://github.com/beckandwhite/VisionKB/actions/workflows/ci.yml)

Turn a folder of screenshots (or other pictures later) into a local, searchable, **LLM-written wiki**.
Raw per-image metadata is extracted with a local vision model, then synthesized
into clustered topic pages + a timeline.

Use cases in mind: 
1. Screenshots
2. random everyday Photos (taken by phone) without context (other than EXIF, GPS)

> Status: **experimental**. The extraction + ingestion pipeline runs; the
> clustering + LLM-wiki synthesis layers are still to be built — see
> [implementation.md](Plans/implementation.md).

## TLDR

```bash
# 1. Start the backend (and keep it running) for your input folder: 
python3 backend.py --screenshot-dir '~/Library/Mobile Documents/com~apple~CloudDocs/Screenshots/'

# 2. Start the frontend a few minutes later (once you see progress on the backend) to view the results in a browser:
python3 frontend.py --port 8000 --open  # http://127.0.0.1:8000
```

---

## Running with Docker

The whole app runs as two containers -- `backend` (the pipeline) and `frontend`
(the WebUI) -- sharing only a `./workspace` bind-mount. Ollama stays external.

**Prerequisites**

- [Docker](https://www.docker.com) with the Compose plugin.
- [Ollama](https://ollama.com) plus the two models below, running on the host or
  on the LAN. The containers reach it over HTTP via `OLLAMA_BASE_URL`.

```bash
ollama pull muse-glimmer:30b-mlx     # vision model
ollama pull nomic-embed-text         # embedding model
```

**Run it** -- no host `pip` install is needed:

```bash
# Optional overrides (sensible defaults are built in):
#   SOURCE_IMAGES_DIR -> ./images         (bind-mounted read-only into the backend)
#   OLLAMA_BASE_URL   -> http://host.docker.internal:11434
export SOURCE_IMAGES_DIR=/absolute/path/to/your/screenshots
# export OLLAMA_BASE_URL=http://192.168.0.10:11434   # only if Ollama is on another host

docker compose up
# Open the WebUI at http://localhost:8000
```

On first start the `backend` materialises `./workspace/config.json` from
`config.template.json` (so there is nothing to `cp` by hand); edit that file for
per-environment settings, or point `SOURCE_IMAGES_DIR` at your images. Thumbnails
and JSONL results appear live under `./workspace/` on the host (the shared mount).

**Stop it**

```bash
docker compose down
```

> The `backend` image bakes the small `en_core_web_sm` spaCy model at build time
> and replaces the macOS-only `sips` call with Pillow, so the pipeline now builds
> and runs on Linux as well as macOS.

**Screenshots on a network share (server / NAS deployment)**

The backend only ever sees a plain directory at `/data/images`, so a network share
works as long as the Docker host has it **mounted as a normal directory** and you
point `SOURCE_IMAGES_DIR` at that mount point. Mount on the host, not inside the
container -- the container never needs network credentials.

```bash
# Linux, NFS (add to /etc/fstab to survive reboots)
sudo mkdir -p /mnt/screenshots
sudo mount -t nfs nas.local:/export/screenshots /mnt/screenshots

# Linux, SMB/CIFS (use a credentials file rather than password= on the command line)
sudo mount -t cifs //nas.local/screenshots /mnt/screenshots \
  -o credentials=/etc/smb-screenshots.cred,ro,uid=$(id -u),gid=$(id -g)

# Windows + WSL2: the UNC path \\nas\screenshots is mounted via drvfs
sudo mkdir -p /mnt/screenshots
sudo mount -t drvfs '\\nas\screenshots' /mnt/screenshots

export SOURCE_IMAGES_DIR=/mnt/screenshots
docker compose up
```

Notes:

- Keep `./workspace` on **local disk**. The pipeline lock uses `flock`, which is
  unreliable on NFS/SMB; only the (read-only) source images belong on the share.
- Files are tracked by their in-container path (`/data/images/...`), so the same
  library keeps its history if you move the mount to a different host path.
- The mount must be up *before* `docker compose up`. A share that is unmounted,
  missing or unreadable looks like an empty folder to the walk, so on start the
  backend prints a `WARNING:` to stderr (`docker compose logs backend`) when the
  source folder does not exist, is unreadable, or contains no supported images.
- The scan is a plain `os.walk`; large shares are slow to list the first time, and
  `mtime` ordering ("newest first") depends on the server's clock/timestamps.
- Not supported yet: S3 / object storage (deferred until there is a concrete need).

**Testing the Docker setup (end-to-end)**

`tests/test_e2e_docker.py` exercises the real compose stack: it builds both images,
runs the backend container over a fixture screenshot, starts the frontend container
and checks what the WebUI serves (health, token gate, timeline, thumbnails, non-root
user, refusal to start without `WEBUI_TOKEN`). Ollama is replaced by a small fake on
the host, so it needs only Docker -- no GPU or models.

```bash
pip install pytest
RUN_DOCKER_E2E=1 python -m pytest tests/test_e2e_docker.py -v   # ~1-5 min, builds images
```

It is opt-in (skipped without `RUN_DOCKER_E2E=1`, so `python -m unittest discover -s
tests` stays fast) and runs in CI as the `docker-e2e` job. Each run uses a throwaway
compose project and a temp workspace; it never touches your `./workspace`.

> The containers run as an unprivileged user, so on Linux the host `./workspace`
> directory must be writable by it (e.g. `chmod 777 workspace`, or a matching uid).
> Docker Desktop on macOS handles this transparently.

---

## What it does, How it is working



Each configured work runs independently for each source picture. The initial
works are `work1` (generic vision query), `work2` (OCR), and `work3`
(classification). `work4` generates thumbnails. Analytical works write separate
JSONL result files using the canonical absolute path as their foreign key. Work4
writes only JPEGs
to `.workspace/<env>/thumbnails/` and records task completion in the tracker.

Every run **also** writes a 320px JPEG thumbnail per annotated image into
`.workspace/<env>/thumbnails/`, refreshed after each image so the WebUI shows
live previews. To skip it, disable `work4` in the environment config by setting
`"enabled": false`. See [“Extending the worker set”](#3-extending-the-worker-set)
for details.

The read-only **frontend** then serves those same artifacts to a browser:

```
                reconcile → work1 / work2 / work3 ... work N

screenshots ──► backend.py ──► .workspace/<env>/

(images)        (one image at a time, so the KB + UI stay live)
                          
                            └───► work1.jsonl + work2.jsonl + work3.jsonl + thumbnails/


 .workspace/<env>/   ──►  frontend.py  ──►  browser (http://127.0.0.1:8000)

 (the exports +         (re-reads per      explore the extracted info:
  thumbnails)           request)           backlog → timeline → tags
```

---

## Prerequisites

On macOS, no `pip` install required — the scripts are **stdlib-only**.

| Requirement | Where | Needed for |
|---|---|---|
| **Python 3.11+** (3.11 verified) | `/usr/bin/python3` | everything |
| **sips** | `/usr/bin/sips` | **no longer a prerequisite** — `work4` does HEIC→JPEG + thumbnails with Pillow now (issue #14); the binary is not called |
| **Ollama** + models below | homebrew | vision + embeddings |
### Ollama models (must be pulled)

```bash
ollama pull muse-glimmer:30b-mlx     # Large vision model  (relatively slow: ~90s/image on an M5 Pro Macbook Pro)
ollama pull nomic-embed-text         # embedding model
```

Start the server and confirm it is up:

```bash
ollama serve &                          # or: it may already be running
curl -s localhost:11434/api/tags | jq   # list models; expect the two above
```

> **Windows (read-only frontend only):** see [`windows-dev-setup.md`](windows-dev-setup.md).
> The backend pipeline is not Windows-compatible (`fcntl`/`os.uname`); it no longer
> calls the macOS-only `sips` (Pillow replaced it, issue #14) and runs in Docker on Linux.
---

## Layout

  ```
 Repo/
  ├── tracker.py              # source manifest + generic task lifecycle
  ├── config_loader.py         # environment configuration and artifact paths
  ├── environment_admin.sh     # init / decomm of environments
  ├── frontend.py              # read-only WebUI over the tracker + exports
  ├── backend.py               # generic per-source work runner
    ├── work1.py                # generic vision query
    ├── work2.py                # OCR extraction
    ├── work3.py                # classifier
    ├── work4.py                # thumbnail generation
     ├── work5.py                  # dataset-wide similarity/duplicate producer
     ├── work6.py                  # dataset-wide n-gram TAG candidate miner
     ├── work7.py                  # dataset-wide typed canonical tag registry + AKA
      ├── config.template.json     # canonical config + TAG_LIST; seeds every env
      └── .workspace/              # default env config + isolated per-env folders
           └── <env>/              # per-env config + annotations/tracker/KB artifacts
```
 ```

 Images themselves live in the configured source folder. Omit `-env` to use the
 default — the `.workspace/` directory itself — or select a named environment:

 ```bash
 python3 backend.py                       # default (.workspace/)
 python3 backend.py -env QA
 python3 backend.py -env PRD-iCloud-Screenshots
 python3 backend.py -env NEWENV           # auto-created on first run
```

Images themselves commonly live in iCloud:
`~/Library/Mobile Documents/com~apple~CloudDocs/Screenshots/`

`backend.py` defaults to the active environment's `source_dir`; point it elsewhere with
`--screenshot-dir` (see "How to use" below).

The environment's `_tracker.json` is the **queue ledger**. It contains a source
manifest and independent `(source, work)` tasks. Sources store the canonical
absolute path, filename, creation time, discovery time, and modification time.
Tasks store only worker lifecycle telemetry: `worker_started_at`, `worker_id`,
`worker_finished_at`, and tracker-owned `status` (`pending`, `running`,
`finished`, or `error`). Work output belongs in that work's result artifact;
failure details are stored inside its `output`.

---

## How to use

### 1. Run configured works

```bash
# run up to 5 pending work tasks
python3 backend.py --count 5

# use the environment's configured limit (QA=100)
python3 backend.py -env QA

# scan a different folder with --screenshot-dir
python3 backend.py --screenshot-dir '~/Library/Mobile Documents/com~apple~CloudDocs/Screenshots/' --count 5

# classify all remaining unprocessed files (no limit)
python3 backend.py                    # configured limit; --count 0 = all remaining
```

`.workspace/<env>/_tracker.json` is a **self-maintaining source/task registry**. Each run:

1. **Reconciles** the source folder into the tracker — every file is stored (keyed
  by absolute path) with its filename and filesystem timestamps; files new since the last
   run are **appended** automatically.
2. **Creates independent tasks** for each enabled per-source work.
3. **Claims and finishes tasks** independently. A changed source mtime resets its
  tasks for the new input version.

- **Re-runs skip what's done.** A re-run with no new files prints *Nothing to do*
  and does no vision work. Add a file (or run with more of them present) and only the
  new/unprocessed ones are picked up.
- **`--count N` counts work tasks**, not pictures. A picture with four enabled
  works consumes four task slots.
- Checkpointed atomically (`tmp` + `os.replace`) after task progress and at end of run.
 - `--screenshot-dir` overrides the active environment's configured source folder;
   generated outputs stay inside `.workspace/<env>/`, not in the scanned folder.
 - HEIC files are auto-converted via Pillow; oversized images are downscaled.
- Worker lifecycle fields are limited to `input_modified_at`,
  `status`, `worker_started_at`, `worker_id`, and `worker_finished_at`.

Each configured per-source work is independently claimable and resumable. The
work1, work2, and work3 write their configured JSONL result files. Work4 writes only JPEG files in
`.workspace/<env>/thumbnails/` and records task completion in the tracker. Other
analytical works can write their own JSONL result stream without changing the
tracker schema.

### 2. Dataset-wide producers

Some operations need the complete source set and are not one task per image.
Duplicate finding is the first example:

```bash
python3 work5.py -env DEV
```

It scans all configured pictures, finds exact SHA-256 duplicates, and atomically
writes `.workspace/DEV/duplicatefinder.jsonl`. Each group contains the absolute
path foreign keys plus file sizes, a run ID, and the input picture count. Source
filenames and dates are joined from the tracker. A later consumer can process this artifact without
rerunning the scan or involving the worker queue.

Two more producers follow the same pattern:

- `python3 work6.py -env DEV` mines frequent 1/2/3-gram TAG candidates from the
  work1 answers and writes `.workspace/DEV/work6_tag_candidates.jsonl`, a flat
  list for human cherry-picking into the canonical `TAG_LIST`.
- `python3 work7.py build -env DEV` builds the typed canonical tag registry with
  an AKA layer at `.workspace/DEV/canonical_tags.json`, from the environment's
  `named_entities.jsonl` (+ optional work6 candidates). Its `resolve` subcommand
  tags each screenshot against the registry and `apply` folds human review
  decisions back in. Design: [NamedEntityRecognition_v3.md](Plans/NamedEntityRecognition_v3.md).

  **Rebuilds are persistent.** `build` reads the existing registry at its
  destination (a missing file is a normal first build) and reconciles it with the
  freshly generated entities before writing anything, so re-running it does not
  discard human review:
  - Entities are matched by exact `id`, then by a unique folded name key
    (`Wittek Adam` matches `Adam Wittek`). A matched entity keeps its `id`,
    canonical display, `status` and every `kind: "aka"` alias verbatim (a prior
    entry always wins over a generated one with the same folded form, and nothing
    without `by: "human"` is ever promoted to confirmed). `count`, `type`,
    `confidence` and orthographic variants are refreshed from the current input,
    never summed with old values.
  - Rejected (`status: "deprecated"`) proposals stay as tombstones and are not
    proposed again; undecided proposals are regenerated from the current input.
  - A curated entity (one with an AKA alias or a rejected proposal) that no longer
    appears in the input is kept with `count: 0`; an uncurated one is dropped as before.
  - `--backup` writes `aliases.curated.json` from the reconciled registry, so a
    rebuild keeps the previously confirmed AKA subset.
  - Ambiguity never gets guessed: an existing registry that is unreadable, not a
    list of entity objects, has duplicate `id`s, or matches more than one entity
    makes `build` exit with an error **before** the registry or the backup is
    touched. Fix or move the file and re-run. Concurrent `build`/`apply` runs are
    not coordinated.

### 3. Extending the worker set

To add a new per-picture operation, create the next worker module from
`new_worker_template.py` (the `work6`/`work7` numbers are taken by the
dataset-wide producers above):

```bash
cp new_worker_template.py work8.py
```

Then update the copy:

1. Set `NAME = "work8"`.
2. Implement `run(source, config)`. The in-memory `source` object contains the
  canonical `source_key`; return a JSON-serializable result record containing
  only `source_key` and `output`, normally using `work_common.result_record(...)`.
3. Add the handler import and registration in `backend.py`:

```python
import work8

HANDLERS = {
    "work1": work1.run,
    "work2": work2.run,
    "work3": work3.run,
    "work4": work4.run,
    "work8": work8.run,
}
```

4. Add the work to the selected environment's `config.json`:

```json
{
  "name": "work8",
  "scope": "per_source",
  "handler": "work8",
  "output": "jsonl",
  "result_file": "work8.jsonl",
  "enabled": true
}
```

The runner creates one Work 8 task for every source, claims it independently,
and writes results to `.workspace/<env>/work8.jsonl`. A work can be disabled
without removing its historical task or result data by setting `enabled` to
`false` for future runs.

**Run only one worker.** `backend.py` runs every enabled per-source work, and the
individual modules (`work1`–`work4`) have no `__main__`, so they cannot be run
directly — only the dataset-wide producers (`work5.py`, `work6.py`, `work7.py`)
are standalone. To process a single worker, in
`.workspace/<env>/config.json` set `"enabled": true` for it and `"enabled": false`
for the others, then run `backend.py` as usual (`backend.py` runs only the enabled
per-source works). This is per-environment and affects all
future runs; historical task and result data are preserved. A `--only`/`--work`
flag that avoids editing JSON per run is proposed in `Plans/env_admin.md`.

For a file-producing worker, use `"output": "files"`, add an `output_dir`, and
write the derived files from `run()`. Work 4 is the example: its JPEG files are
the result and the tracker records only worker completion. Dataset-wide
operations should remain separate producer scripts like Work 5 rather than
creating one task per source.

`new_worker_template.py` is deliberately a dummy implementation. It returns a
placeholder result and performs no model call, filesystem scan, or external
side effect until you replace its `run()` body.

`backend.py` is incremental: completed tasks are skipped on later runs. A
second writer for the same environment exits cleanly while another run holds
the environment lock; use `--wait` when waiting is preferred.

For a bounded nightly run, stop before starting another task at the next local
06:00 deadline:

```bash
python3 backend.py -env PRD-iCloud-Screenshots --until 06:00
```

For cron, use `run.sh` with an explicit environment. Example copy-paste entry:

```cron
0 0 * * * /Users/t/git/VisionKB/run.sh -env PRD-iCloud-Screenshots --until 06:00 >> /Users/t/git/VisionKB/pipeline.log 2>&1
```

Cron does not run reliably while the Mac sleeps, and Ollama plus the configured
source folder must be available. At roughly 90 seconds per image, 2,000 images
requires about 50 hours of model time before failures or duplicates.

You can also consider [adjusting the powermode on your mac from CLI](https://en.wikipedia.org/wiki/Pmset) (specially if its a notebook):

```zsh
sudo pmset -a lowpowermode 1 
```

### Backend options

`backend.py` is the per-source worker entry point. It interleaves reconciliation,
task claiming, handler execution, result writing, and tracker checkpoints.
All options are passed on its command line:

| Flag | Meaning |
|---|---|
| `-env NAME` | Named environment under `.workspace/<NAME>/` (e.g. `QA`, `DEV`, `PRD-iCloud-Screenshots`, `PRD-OneDrive-Pictures`). Omit it to use the default — the `.workspace/` directory itself. An unknown name is auto-created on first run. `frontend.py` instead refuses unknown names and lists the available ones. |
| `--screenshot-dir PATH` | Scan a folder other than the environment's configured `source_dir`. Generated outputs still land in `.workspace/<env>/`, not the scanned folder. |
| `--count N` | Process up to **N** pending work tasks (a picture with **N** enabled works consumes **N** slots). Omit it to use the environment's `processed_limit` (DEV = 5, PRD = 0); `0` = all remaining. |
| `--until HH:MM` | Stop before starting the next image once the local wall-clock deadline passes (for a bounded nightly/cron run). |
| `--wait` | Wait for the environment lock instead of exiting cleanly when another run holds it. |

- **Incremental.** Completed files are skipped on later runs; a re-run with no
  new files prints *Nothing to do* and does no vision work.
- **One writer per environment.** A second `backend.py` for the same env exits
  cleanly while another run holds the lock; use `--wait` to queue instead.
 - **Companion scripts.** `run.sh` is the thin cron wrapper. `work5.py`
   is a separate dataset-wide producer and writes `duplicatefinder.jsonl`.
   `environment_admin.sh` initializes and decommissions environments and is
   documented in "Environment administration" below.

<!---
### 4. Query (FTS5 full-text)

```bash
python3 - <<'PY'
import sqlite3
c = sqlite3.connect(".workspace/PRD-iCloud-Screenshots/wiki.db")
for cap, in c.execute("SELECT caption FROM screenshots_fts "
                      "WHERE screenshots_fts MATCH 'terminal OR coding' LIMIT 10"):
    print(cap[:100])
PY
```

 (Embedding/semantic search and the clustered **LLM-wiki** layer are planned —
 see [implementation.md](Plans/implementation.md) Stage 5.)

-->

 ### 4. WebUI (timeline + backlog dashboard)

 A dependency-free single-page viewer over the pipeline artifacts (stdlib
 `http.server` + vanilla JS; no build). Read-only — it never writes or touches
 the pipeline scripts; every source file is re-read per request, so a live
`backend.py` run shows up without a restart.

 ```bash
python3 frontend.py -env PRD-iCloud-Screenshots --port 8000 --open               # http://127.0.0.1:8000
python3 frontend.py -env PRD-iCloud-Screenshots --port 8000 --open
# The UI reads the selected environment's tracker, annotations, exports, and thumbnails.
 ```

 The WebUI defaults to the `.workspace/` root (omit `-env` to match). Use the same
 `-env` value as the pipeline so the UI and processor point at the same isolated
 workspace, for example:

 ```bash
 python3 backend.py                         # default (.workspace/)
 python3 frontend.py --port 8000 --open     # default (.workspace/)
```

 Three sections, top → bottom:
 - **Backlog** — funnel of pipeline stages as % of the tracker total
   (`_tracker.json` `total_files` ≈ 2027): *Scanned → Vision attempts →
   Vision ok → Annotated → Wiki-ingested*, plus a time-equivalent backlog
   (`avg latency × remaining` → ETA + projected finish), status chips
   (`ok / fail / error / pending`, plus `ingested` + `thumbnails` from the builder), and a per-run latency sparkline.
 - **Timeline** — rows based on tracker `sources`, enriched from `_annotations.jsonl` and
   `wiki.ndjson` (filename key), newest first; filters by modification-time range,
   tag / status / free-text search; click a row to expand available OCR / entities /
   tags and an "open original" link. Pending tracker files are included with empty
   annotation fields.
   The `/api/timeline` endpoint accepts inclusive `mtime_from` and `mtime_to` epoch
   seconds and returns `mtime_min_epoch`, `mtime_max_epoch`, and 48 `mtime_buckets`
   derived from valid tracker `mtime_iso` values. Invalid timestamps are excluded
   from the heatmap domain.
 - **Tags** — `top_tags` bars + `edges` co-occurrence list from
  `tags_index.json`; clicking a tag filters the timeline.

 Thumbnails render live once work4 has populated `.workspace/<env>/thumbnails/`
 (it runs by default); until then rows show a placeholder. See
 [WebUI-1.0-plan.md](Plans/WebUI-1.0-plan.md) for the design.

  **Monitoring:** unauthenticated `GET /metrics` exposes the
  `http_request_duration_seconds` histogram and the `tasks_in_error{work=...}`
  gauge. The gauge is the current error backlog from the tracker, not a cumulative
  count of failed attempts: retries can move it down to zero, and every work
  represented in the current task map is emitted with a zero or positive value.
  In monitoring queries, migrate from `tasks_failed_total` counter `rate()` or
  `increase()` queries to current-state queries on `tasks_in_error`; no durable
  attempt-failure history is available.

 ---

 ## Environment administration

 Every config is seeded from `config.template.json`, the single source of truth
 for the schema and the canonical `TAG_LIST`. Manage environments with
 `environment_admin.sh`:

 ```bash
 ./environment_admin.sh init                         # refresh/create the default (.workspace/)
 ./environment_admin.sh init --source ~/iCloud/Screens/
 ./environment_admin.sh init QA --source ~/iCloud/Screens/    # create a named env
 ./environment_admin.sh init                         # interactive: prompts name + source
 ./environment_admin.sh decomm QA                     # remove a named env (confirms)
 ./environment_admin.sh decomm QA --yes              # skip confirmation
 ```

   - **Default is the `.workspace/` root.** Omit `-env` everywhere to use it; its
    `config.json` is created from the template on first use (see below) or by `init`.
    A named env is a subfolder.
   - **First-run initialisation.** The first `backend.py` run without `-env` writes
    `.workspace/config.json` by copying the template and setting its `source_dir`
    (from `--screenshot-dir` if given, else prompted on a terminal, else the template
    default). `backend.py -env NEWENV` likewise creates `.workspace/NEWENV/config.json`
    (inheriting the root's `source_dir`); a typo such as `-env QAl` is allowed.
    `frontend.py` never creates a config — it requires one and, if missing, tells you
    to run `backend.py` first.
   - **Refresh / create explicitly.** `init` prompts only for **name** and **source
    folder**; everything else comes from the template. Use `--force` to overwrite an
    existing config.
 - **Name validation.** Names are `[A-Za-z0-9._-]`; path traversal (`..`, `/`, a
   leading dot) is rejected.
 - **`decomm` is a full nuke** of `.workspace/<NAME>/` (RAW + KB + config +
   thumbnails + lock). The default workspace is **forbidden** as a target, and a
   decomm is **refused while that env's `.pipeline.lock` is held** (a stale lock is
   released). Source images are **never** touched. Per-env configs are git-tracked,
   so a decomm surfaces as a git deletion.
 - **Power users** edit `.workspace/<env>/config.json` directly; `init` will not
   clobber it without `--force`.

 ---

 ## Gotchas (read these first)

- **`backend.py` defaults to the active environment's source folder**
   (`~/Library/Mobile Documents/com~apple~CloudDocs/Screenshots/`); pass
   `--screenshot-dir` to scan elsewhere. On the first run without `-env` it also
   writes `.workspace/config.json` (a copy of the template with this `source_dir`
   baked in); outputs (`_tracker.json`, `_annotations.jsonl`) are written next to the
   script, not into the scanned folder. The existing `_annotations.jsonl` is real
   history (5 records); its old flat-index `_tracker.json` is auto-migrated — the
   registry is rebuilt from the folder + those annotations on the first run.
- **Environment selection matters.** Use `-env` consistently for `backend.py`
  and `frontend.py`; all annotations, tracker state, database, exports, and
  thumbnails are isolated under `.workspace/<env>/`.
- **Cost: ~90 s/image with muse-glimmer:30b.** Ollama is effectively single-stream,
  so Python "concurrency" won't speed up vision. For the full ~2,000 images, see the
   dedup + cheaper-model strategy in [implementation.md](Plans/implementation.md).
  - **python3 is 3.11**: scripts remain stdlib-only.
 - **OCR is the vision model's, English-leaning:** non-English text won't be read
   well (there is no separate tesseract/ffmpeg in the pipeline; image ops use
   Pillow for HEIC→JPEG + thumbnails, not an external binary — issue #14).

 ---

## Data files

| File | Purpose |
|---|---|
| `_annotations.jsonl` | one JSON record per image (append, never rewritten) |
| `_tracker.json` | versioned registry (`sources` + `tasks` + `runs`; see "Tracker format") — the progress ledger |
| `tracker.py` | shared tracker module used by `backend.py` and `frontend.py` |
| `config_loader.py` | per-environment config + artifact paths (used by `backend.py` + `frontend.py`) |
| `telemetry.log` | (retired) telemetry now lives in `_tracker.json` |
| `.workspace/<env>/wiki.db` | Environment-specific SQLite: screenshots, tags, ocr_lines, entities, embeddings, FTS5 |
| `.workspace/<env>/wiki.ndjson` | flat dump of all records |
| `.workspace/<env>/tags_index.json` | tag frequencies + co-occurrence edges |
| `.workspace/<env>/thumbnails/` | 320px JPEG thumbnails (optional) |

---

## Tracker format (`_tracker.json`)

A versioned, self-maintaining registry: a source manifest, a per-`(source, work)`
task map, and a per-run summary. The on-disk payload carries `schema_version` 3.

```json
{
  "schema_version": 3,
  "sources": {
    "/abs/path/Screenshot 2026-08-25 at 11.51.49.png": {
      "filename":      "Screenshot 2026-08-25 at 11.51.49.png",
      "created_at":    "2026-08-25T09:51:55.521349+00:00",
      "modified_at":   "2026-08-25T09:51:55.521812+00:00",
      "discovered_at": "2026-08-25T14:31:23.659223+00:00",
      "missing":       false
    }
  },
  "tasks": {
    "b3f9c1a4e2d7…": {
      "source_key":        "/abs/path/Screenshot 2026-08-25 at 11.51.49.png",
      "work_name":         "work1",
      "input_modified_at": "2026-08-25T09:51:55.521812+00:00",
      "status":            "finished",
      "worker_started_at": "2026-08-25T10:53:11.478622+00:00",
      "worker_id":         "myhost:4242",
      "worker_finished_at": "2026-08-25T10:53:44.490565+00:00",
      "retry_count":       0
    }
  },
  "runs": {
    "last_run_at":        "2026-11-20T06:45:41.568450+00:00",
    "last_count_param":   0,
    "total_files":        2516,
    "processed":          7473,
    "unprocessed":        81,
    "new_this_run":       0,
    "processed_this_run": 2,
    "errors_this_run":    2,
    "status":             "running",
    "task_counts":        { "work1": { "finished": 2505, "pending": 13 } }
  }
}
```

- **`sources`** — keyed by the source's absolute path; each record holds `filename`,
  `created_at`, `modified_at`, `discovered_at`, and `missing`. `reconcile` appends new
  files and refreshes the timestamps of existing records while keeping their identity
  and `discovered_at`.
- **`tasks`** — one task per `(source, work)`, keyed by a stable SHA-256 of
  `source_key` + NUL + `work_name`. A task stores worker lifecycle only:
  `input_modified_at` and `status` (`pending`, `running`, `finished`, `error`), plus
  `worker_started_at`, `worker_id`, `worker_finished_at`, and `retry_count` (a failed
  task also records `last_error` / `last_error_at`). A changed source `modified_at`
  resets the task to `pending` and clears the worker fields (the re-ingest path).
- **`runs`** — the last run's summary; `status` is `reconciled`, `running`,
  `completed`, or `deadline-reached`, and `task_counts` gives per-work finished/pending.
- Old flat-index / pre-schema-3 checkpoints (`last_processed_index`, `files`, …) are
  detected and ignored; the registry is rebuilt from the folder on first run.

---

## Annotation format (`_annotations.jsonl`)

The raw per-image output of the classifier — one JSON object per line, appended
as each image finishes and never rewritten (the durable source of truth; the
tracker and `wiki.db` are derived from it).

```json
{
  "filename":        "Screenshot 2026-07-06 at 16.04.29.png",
  "filepath":        "/abs/path/Screenshot 2026-07-06 at 16.04.29.png",
  "mtime_iso":       "2026-07-06T14:04:34.841885+00:00",
  "tags":            ["conference-call", "video-call-screen", "participant-grid"],
  "OCR_text":        ["Microsoft Teams", "Welcome to Agentic Value — Team Kick-off", "SAP"],
  "entities":        ["Microsoft Teams", "SAP", "Doerflinger, Joerg"],
  "caption":         "A Microsoft Teams meeting with a 34-participant grid shows a cartoon living room with the SAP logo.",
  "quality_score":   5,
  "embedding_vector": [768 float32 values from nomic-embed-text]
}
```

Field glossary:

- `filename` / `filepath` — source image name and its absolute path (the tracker
   keys by `filepath`).
- `mtime_iso` — source file mtime in ISO-8601 UTC; drives KB re-ingest (a newer
   `mtime` means "re-ingest this row").
- `tags[]` — scene tags chosen from the environment's `TAG_LIST` (at least one if
   anything matched).
- `OCR_text[]` — visible text lines, produced by the **vision model** (not an
   external OCR engine).
- `entities[]` — notable named entities the model saw on screen.
- `caption` — a one-sentence plain-English description of the screenshot.
- `quality_score` — integer 1–5, the model's confidence the shot is crisp/readable
   (5 = clearly readable, 1 = blurry/unusable).
- `embedding_vector` — a 768-dim float vector from `nomic-embed-text`, stored in
   `wiki.db` (as a `float32` blob) for planned semantic search.

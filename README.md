SefariaExport
==============

An automated, reproducible pipeline to build Sefaria exports from a MongoDB dump using the official Sefaria-Project exporter, and publish the resulting archives as GitHub Releases.

This repository is a collection of small, composable Bash and Python scripts that:
- Prepare a build environment (tools, Python, MongoDB Database Tools)
- Download a small sample MongoDB dump for quick end-to-end runs
- Clone the upstream `Sefaria-Project` repository and install its dependencies
- Restore the database, run the exporters, verify results
- Package, post-process, and split the archives
- Optionally create a GitHub Release and upload the generated assets


Contents
--------
- Top-level scripts `01_...` to `21_...` implement each step in the pipeline, designed to be run sequentially.
- Supporting Python utilities:
  - `configure_local_settings.py`
  - `ensure_history_collection.py`
  - `run_exports.py`
  - `check_export_module.py`
- GitHub Actions workflow: `.github/workflows/release.yml` for CI-driven builds and releases.


Prerequisites (local)
---------------------
You can run the pipeline on Linux or macOS. The GitHub Actions workflow shows a fully automated reference run. For a local run, install or ensure access to:

- Bash and coreutils — either GNU or BSD/macOS: steps 17 and 18 detect which
  `stat`, `du` and `numfmt` are present and report sizes the same way with
  either. One gap remains on macOS: step 18 only splits an archive larger than
  1.9 GB with a `split` that supports `-d`, which older releases lack.
- Python 3.12 (to mirror CI) with `pip`
- Git, curl, unzip, jq
- MongoDB Database Tools (for `mongorestore`)
- A running MongoDB instance on `localhost:27017`
  - Quick start with Docker: `docker run --rm -p 27017:27017 --name mongo mongo:7`

The scripts will attempt to install/prepare some tools automatically, but having the above ready smooths the process.


Quick Start (local)
-------------------
The scripts are designed to be executed in order. A minimal local end-to-end run using the small sample dump looks like this:

1) Compute a timestamp used for naming artifacts
```
bash 01_compute_timestamp.sh
```

2) Install base tools (curl, jq, unzip, etc.)
```
bash 02_install_base_tools.sh
```

3) Install MongoDB Database Tools (mongorestore)
```
bash 03_install_mongo_tools.sh
```

4) Download a small MongoDB dump suitable for quick tests
```
bash 04_download_small_dump.sh
```

5) Clone the upstream Sefaria codebase
```
bash 05_clone_sefaria_project.sh
```
Set `SEFARIA_PROJECT_REF` to a full commit SHA to pin the checkout; the step
fails if the checkout lands on any other commit.  Without it, the default
branch HEAD is cloned (inside the image: the commit baked by
`resolve_sefaria_project_ref.sh`, if any — see "Baked dependencies" below).

6) Install build dependencies and Python requirements
```
bash 06_install_build_deps.sh
bash 07_pip_install_requirements.sh
```
Step 06 calls `apt-get` only for packages `dpkg-query` reports missing.  Step 07
skips pip only when the venv carries a baked copy of the exact same
requirements.txt bytes; otherwise it installs as before.

7) Fallback build for Google RE2 (only if needed by your environment)
```
bash 08_fallback_built_google_re2.sh
```

8) Prepare local project settings and export directories
```
bash 09_create_exports_dir.sh
bash 10_create_local_settings.sh
```

9) Ensure MongoDB is up, then restore the sample dump
```
bash 11_wait_for_mongodb.sh
bash 12_restore_db_from_dump.sh
```

10) Sanity-check exporter module, run exports, verify outputs
```
bash 13_check_export_module.sh
bash 14_run_exports.sh
bash 15_verify_exports.sh
```

11) (Optional) Drop the database to free space
```
bash 16_drop_db.sh
```

11a) Bundle the referenced images for the library build. This replaces `exports/textimages/` on each run and uses Pillow from step 6 to validate raster images. Each image is limited to 5 MiB and, for raster images, 25 million pixels across all frames. Images already in `textimages-cache/` (`restore_textimages.sh <release tag>` takes them from an earlier archive) are reused if Sefaria's bucket still lists the same MD5, and only the rest are downloaded. Failed downloads are omitted and recorded in `exports/metadata/textimages_report.json` inside the archive. Temporary failures (408, 429, 5xx, timeouts, dropped connections) are retried first: a 429 or a `Retry-After` holds back every request for as long as the server asked (up to 120 s a time) and halves the parallelism once per throttling incident. Images still failing get up to three more passes; the waits between passes do not lower parallelism. No new request starts once the 20-minute budget is exhausted, including requests waiting for a worker slot. If more than 20 images still fail on temporary errors (the limit SeforimLibrary's build accepts), the step fails before the archive is built, so nothing is published; re-run the export. Definitive failures (404, a broken, oversized or placeholder image) never fail the step. The image files and report are excluded from the book changelog.
```
bash 16a_fetch_textimages.sh
```

12) Build and post-process archives. The Docker entrypoint starts compression at low CPU priority once the books are final, overlapping it with the links export. It waits for every remaining export step and image download before packing the rest. A changed book or a failed step discards the partial archive and stops publication. Running step 17 by itself still packs a finished tree.
```
bash 17_build_combined_archive.sh
# Optional content processing helpers:
bash 17a_remove_english_in_exports.sh
bash 17b_flatten_hebrew_in_exports.sh
bash 18_split_archive.sh
```

13) Create and verify an immutable GitHub Release

Dispatch `.github/workflows/release.yml`. Release creation, asset upload,
byte-for-byte verification and final publication are intentionally available
only through that serialized workflow. The legacy `20_...` and `21_...`
scripts fail closed and must not be used.

Notes
- The scripts are idempotent where practical; if something fails, re-running from the last successful step is typically fine.
- By default, scripts assume `localhost:27017` for MongoDB. Adjust environment variables as needed if your setup differs.


Environment variables
---------------------
Some scripts accept environment variables to tweak behavior. Common ones include:

- `PYTHON_VERSION` – Pin a Python version (the CI uses 3.12)
- `MONGODB_URI` – Override the default MongoDB connection string (e.g., `mongodb://localhost:27017`)
- `GITHUB_TOKEN` – Personal Access Token with `repo` scope, required for release steps when running locally
- `RELEASE_TAG` / `RELEASE_NAME` – Override the computed tag/name for releases

Refer to each script for any additional, script-specific variables.


Running in GitHub Actions
-------------------------
The workflow at `.github/workflows/release.yml` provides a full CI pipeline that:
- Spins up a MongoDB service
- Runs the numbered scripts in sequence
- Packages artifacts
- Creates/updates a release and uploads artifacts

Trigger it manually (workflow_dispatch) or configure schedules/conditions as desired. The workflow expects default permissions or a token with sufficient rights to create releases.


Troubleshooting
---------------
- MongoDB connection errors: ensure MongoDB is listening on `localhost:27017` and reachable. If using Docker, check the container logs and port mapping.
- `mongorestore` not found: re-run `03_install_mongo_tools.sh` or install MongoDB Database Tools from MongoDB’s official distribution.
- Python build issues (e.g., `re2`): run `08_fallback_built_google_re2.sh` to build a compatible wheel as a fallback.
- Exporter module not found: run `05_clone_sefaria_project.sh` and `07_pip_install_requirements.sh` again, then `13_check_export_module.sh`.
- Links query plan rejected: `create_critical_indexes.py` checks the actual
  `find().sort({"refs.0": 1})` plan after the upstream index creation pass.
  Upstream can log an index creation error and return successfully, so a blocking
  `SORT` now stops the pipeline before export. Inspect the earlier index errors
  and the usable `refs.0` indexes; valid reverse and compound indexes are accepted.
  The check uses `queryPlanner` with a 10-second server planning limit and does
  not execute the export query to completion. Explain failures also stop the run.

Stage measurements and the query-plan audit are recorded in
[docs/PERFORMANCE_AUDIT.md](docs/PERFORMANCE_AUDIT.md).


Baked dependencies (Docker)
---------------------------
`release.yml` (and the PR image build) runs `resolve_sefaria_project_ref.sh`
before building the image: it resolves the upstream Sefaria-Project commit once
and stages that commit's `requirements.txt` in `build/sefaria-requirements/` and
the SHA in `build/sefaria-ref/` (both gitignored).  The Dockerfile installs the
requirements into `/opt/venv` in a layer keyed on those bytes, so the ~75 s pip
install leaves the weekly whenever upstream did not change requirements.txt.
At runtime step 05 checks out exactly that commit and step 07 compares the
checked-out requirements.txt with the baked copy byte for byte: identical →
pip is skipped; different → the venv is recreated empty and installed from
scratch (the cold path, identical to a run without a baked venv).  A plain local
`docker compose up` without the resolve step bakes nothing and behaves as
before.

The base image is pinned by digest (`ARG BASE_IMAGE` in the Dockerfile), because
every republished `ubuntu:24.04` invalidated the whole layer cache.  Security
updates therefore arrive only when the digest is bumped: do it deliberately
(monthly, or on an Ubuntu security notice for an installed package) with
`docker buildx imagetools inspect ubuntu:24.04 --format '{{json .Manifest.Digest}}'`.


Performance report and provenance
---------------------------------
Every numbered step runs under `perf_report.py step` (wall, user/sys CPU, peak
RSS of the step's process tree, bytes read/written, container cgroup CPU/IO),
and a background sampler records disk, memory and CPU every
`PERF_SAMPLE_INTERVAL` seconds (default 5).  The entrypoint writes
`output/performance/performance_report.json` from its EXIT trap, so a failed
run reports too.  Scripts can split themselves into stages with
`python3 perf_report.py mark begin|end <stage>` (or `perf_report.mark()` /
`perf_report.stage()` from Python); without `PERF_DIR` this is a no-op.
`output/provenance/environment.json` (written by `record_environment.py`)
records the exporter and Sefaria-Project commits, image id/digest, mongod
buildInfo, tool versions, a sorted `pip freeze --all` with its sha256, and the
policy environment variables.  Neither ever goes under `exports/`, which is
hashed into `manifest.txt`.  `release.yml` uploads both directories as the
`performance-<run>-<attempt>` artifact and renders a summary table (container
steps plus the job's own host-side steps) on every outcome.

Disk: `release.yml` measures free space on `/` first and runs the runner cleanup
only below `DISK_SKIP_CLEANUP_GIB`; below `DISK_HARD_MIN_GIB` after cleanup the
job stops before any expensive work.


Tuning knobs (issue #8)
-----------------------
Every default below is the measured, byte-safe choice; the knobs exist so the
export benchmark (`.github/workflows/export-benchmark.yml`) can A/B them on
the real runner.  None changes an exported byte unless stated.

| Variable | Default | Effect |
|---|---|---|
| `SEFARIA_ZSTD_LEVEL` | `16` | zstd level for the archive (1–19). Archive bytes only. |
| `SEFARIA_ZSTD_LONG` / `SEFARIA_ZSTD_JOB` / `SEFARIA_ZSTD_OVLOG` | `27` / `16M` / `6` | zstd geometry. The window is capped at 27: every consumer decodes with zstd's default limit. |
| `SEFARIA_INDEX_BUILD` | batched | `upstream` runs Sefaria's one-index-at-a-time `ensure_indices()` instead. |
| `SEFARIA_INDEX_BUILD_PARALLELISM` | `2` | Collections built concurrently (one `createIndexes` per collection). |
| `SEFARIA_INDEX_BUILD_MEMORY_MB` | `0` | `maxIndexBuildMemoryUsageMegabytes`; 0 keeps mongod's 200 MB. |
| `SEFARIA_INDEX_SET` | `read` | `read`: upstream's full set on the collections the export reads (`export_read_collections.json`, from the query profile) plus `topics.slug`; the others get none, and `verify_unread_collections.py` fails the run if the export scanned one of them. `full`: exactly upstream's set. `export`: a reviewed per-index subset (`SEFARIA_EXPORT_INDEX_SET_FILE`). Any doubt falls back to `full`. |
| `SEFARIA_MONGO_PROFILE` | `0` | `1` records every query (benchmark only) into `output/profile/`. |
| `MONGORESTORE_BATCH_SIZE` | `10000` | mongorestore `--batchSize`. Insertion workers > 1 are refused: they reorder RecordIds, hence ties in the links sort. |
| `MONGO_WT_CACHE_GB` / `MONGO_MEMORY_LIMIT` | `4.5` / `7g` | mongod WiredTiger cache and container limit (compose interpolation; releases before issue #8 used 2.5 / 6g). |
| `SEFARIA_DUMP_GENERATION` | latest | Pin the GCS dump object generation; provenance goes to `output/provenance/dump.json`. |
| `SEFARIA_LINKS_BATCH_SIZE` | driver default | Links cursor batch size. |
| `SEFARIA_LINKS_REF_CACHE` | `4000000` | Bounded per-ref cache in the links loop (~250 B/entry; the corpus has ~3.0M distinct refs). `0` = off. |
| `SEFARIA_LINKS_PREFETCH_DOCS` | `100000` | Background cursor prefetch for the links loop. `0` = off. |
| `SEFARIA_EXPORT_PROFILE` / `SEFARIA_PROFILE_DIR` | off / `output/profile` | cProfile a stage (`links`, a list, or `all`). |
| `SEFARIA_EXPORT_CONTINUE_AFTER_LOSS` | `0` | `1` keeps exporting after merged/versions lost a title (diagnostics; still exits 1). |
| `SEFARIA_CHAIN_HEAD_WORKERS` | `8` | Parallel metadata downloads in `resolve_release_chain_head.py`. |

When a text is lost, `exports/metadata/export_report.json` now also carries
`stages_not_run` (and `stage_failed` when a stage raised); a successful report
is byte-identical to before.

Reproducible archives locally: step 17 needs GNU tar's `--sort=name`.  On macOS
`brew install gnu-tar` provides `gtar`, which the script picks up; without it
the step warns and builds a valid but member-order-dependent archive.


Recovering a failed publish
---------------------------
When `release.yml` fails *after* its export succeeded (changelog, metadata,
intent, draft/upload, read-back verification or publish), it saves the release
inputs it had already produced as the Actions artifact
`release-checkpoint-<run>-<attempt>` (14 days): the archive part(s),
`manifest.txt`, `titles.json`, the outputs of every later step that succeeded,
the resolved previous release, and `checkpoint.json` with the run's identity
and the size and sha256 of every file.  The run's log ends with a notice
naming the run id and attempt.  A successful run saves nothing: both
checkpoint steps are skipped, and the publish steps run the same commands as
before from `publish_release.sh`.

To finish that release without exporting again, run **Recovery · Finish a
failed Sefaria publish from its checkpoint** (`publish-recovery.yml`) with the
failed run's id (and its attempt, if not the latest).  It shares
`release.yml`'s concurrency group, so it never runs beside a weekly.  It
publishes under the failed run's tag, run id, attempt and exporter commit, so
the release is byte-for-byte the one that run would have published, and then
posts to the forum (if that run asked to) and dispatches the downstream sync
exactly as the weekly does.  It stops without writing when:

* the run is not a completed, failed `release.yml` run of this repository whose
  export and checkpoint upload succeeded;
* any checkpoint file or `checkpoint.json` does not match;
* the immutable chain head is no longer the release that run built on — a
  newer release was published since, and publishing the old snapshot would
  fork the chain or follow a newer snapshot with an older one.  Start a new
  export instead;
* the tag already has a published release (published releases are never
  rewritten; a missing downstream dispatch is recovered by
  `reconcile-downstream.yml`), a bare git tag, or more than one draft.

The only thing it removes is that run's own unpublished draft (same tag,
target commit and title), which nothing consumes, before uploading the assets
again and verifying them byte for byte.  If the changelog had not been
written, it unpacks the archive into `exports/` (the archive is exactly that
tree) and regenerates it.  The weekly orchestrator in otzaria-library has
already recorded the failed run; the recovery's own dispatch is what starts
the downstream sync.


Project goals and scope
-----------------------
This repository focuses on orchestration and reproducibility of Sefaria exports. It does not modify Sefaria content or implement the exporter itself; those come from the upstream `Sefaria-Project`.


License
-------
This project is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0). See `LICENSE` for details.

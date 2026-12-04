# Export performance and query-plan audit

## Measured stages

The successful [2026-11-05 release run](https://github.com/Otzaria/SefariaExport/actions/runs/42053963528)
used this repository at `7ba4bb5983eb84011b7b6898405c81ba04463ed4` and
Sefaria-Project at `72be3076c9ea05917d8b1130c5827b7088b26c76`.
The following measurements come from that run's log, not a local benchmark.

| Stage | Observed duration |
| --- | ---: |
| Docker Compose pipeline | 32m25s |
| Mongo data restore | approximately 96s |
| Upstream index creation | 327s |
| Author export | approximately 0.025s between stage markers |
| Hebrew merged export | approximately 42s |
| Hebrew version export | approximately 11.2s including enumeration; progress timer reports 9s |
| Links export | 7m21s for 5,191,601 source links |
| Schemas | 54s |
| TOC | 2s |
| Archive compression | 662s |

The stage boundaries and rounded progress timers differ slightly, so these
figures should not be summed as an exact breakdown of the whole job. The job
also includes setup, download, verification, and other orchestration.

The existing compression worker count and job geometry already reflect earlier
benchmarks in `17_build_combined_archive.sh`. The links loop already streams a
Mongo cursor. Neither is rewritten by this audit. In particular, the small
version-enumeration and author stages do not justify building new indexes just
because a synthetic query plan contains `COLLSCAN`.

## Confirmed reliability gap

At the exact Sefaria-Project revision above,
[`ensure_indices()`](https://github.com/Sefaria/Sefaria-Project/blob/72be3076c9ea05917d8b1130c5827b7088b26c76/sefaria/system/database.py)
catches each `OperationFailure`, prints it, and continues. Its successful return
does not prove that the critical `links.refs.0` index was created. Previously,
`create_critical_indexes.py` nevertheless printed that all indexes were ensured.

A local reproduction on MongoDB **6.0.29**, with PyMongo **4.15.3** and 5,000
synthetic link documents, created an incompatible index named `refs.0_1` before
calling the actual upstream helper. The helper printed `IndexKeySpecsConflict`
and returned `None`. Explaining the exporter's unchanged
`find({}).sort({"refs.0": 1})` still produced `SORT -> COLLSCAN`.

After creating a usable index, the same query produced `FETCH -> IXSCAN`.
A descending index scanned backwards, and a compound index beginning with
`refs.0`, also produced plans without a blocking sort. This proves the failure
mode and the guard's acceptance criteria; it is not a production speedup claim.

## Guard after index creation

`create_critical_indexes.py` now requests `explain` with explicit
`verbosity: "queryPlanner"` and a 10-second server planning limit. It uses the
exporter's exact find/sort shape with no hint. It then checks the winning logical
plan, accepting classic and SBE wrappers and ignoring rejected alternatives.

A blocking `SORT`, an unrecognized plan, or an explain error stops the pipeline
before exports begin. A valid reverse or compound index is accepted. The log
reports index-creation elapsed time and the verified links plan's stages and index
names; it does not claim that every upstream index was validated.

`queryPlanner` does not execute the export query to completion, unlike
`executionStats` or the command's default `allPlansExecution` mode. This check
does not change the export cursor, add an index, use a hint, or write measurement
data into the deterministic release artifacts.

## Additional synthetic query measurements

On the same local Mongo version, with the canonical upstream index definitions,
3,000 synthetic text documents and 1,000 synthetic topic documents gave:

| Current query shape | Winning plan | Documents examined |
| --- | --- | ---: |
| Distinct text titles | `PROJECTION_COVERED -> DISTINCT_SCAN` on `title_1` | 0; 1,000 distinct keys |
| Hebrew title/license population | `PROJECTION_SIMPLE -> COLLSCAN` | 3,000 |
| Hebrew versions for 30 chosen titles | `FETCH -> IXSCAN` on `title_1` | 90; 72 returned |
| Author topic projection | `PROJECTION_SIMPLE -> COLLSCAN` | 1,000; 100 returned |

Only these local fixture probes used `executionStats`. Their cardinalities do
not represent the production dump, and they do not establish production latency
or a reason to add indexes. Live production `explain` output was not available
during this audit; subsequent normal runs will verify and log the actual links
plan after the index creation pass.

### Explain deadline regression

The 10-second `maxTimeMS` belongs on the outer `explain` command, alongside
`verbosity`. MongoDB 6.0.29 ignores it when nested inside the explained `find`.
This was reproduced with PyMongo 4.15.3 using the server's
`maxTimeAlwaysTimeOut` failpoint: the nested form returned successfully while
the outer form raised `ExecutionTimeout` (code 50). See MongoDB's
[SERVER-127001](https://jira.mongodb.org/browse/SERVER-127001).

An optional integration suite launches its own temporary localhost MongoDB
with test commands enabled; it never connects to an existing database. It
checks the production deadline with that failpoint and verifies real plans for
missing, ascending, descending, and compound sort indexes. Run it with:

```sh
MONGOD_BINARY=/absolute/path/to/mongod python3 -m unittest -v test_critical_indexes_mongo.py
```

PyMongo must be installed in the test environment. Without `MONGOD_BINARY`,
these integration tests are skipped; the regular mocked unit suite still runs.

## Regression checks

```sh
python3 issue8_baseline.py
python3 -m unittest -v test_critical_indexes.py
python3 -m unittest discover -v
```

`issue8_baseline.py` fetches the exact pre-optimization commit when a shallow
checkout lacks it. CI and the release/recovery preflights run it before the
tests; a missing baseline or failed fetch is an error, rather than a skipped
differential test.

The focused tests cover swallowed index creation errors, valid reverse and
compound indexes, classic/SBE/nested plans, rejected alternatives, empty `EOF`
plans, command errors, unknown explain output, and failure before a success log.
They are included in both the normal test workflow and the release preflight.

## Issue #8 implementation (December 2026)

Every number below comes from `.github/workflows/export-benchmark.yml`, which
runs the master commit and the candidate commit on separate GitHub runners at
the same time, pinned to the same dump generation (`1796260340954594`) and the
same Sefaria-Project commit, and then compares every exported byte.  Runs
47202654138, 47211307620 and 47221011331 (5–6 legs each).

### Output equivalence

The benchmark normalizes only the order of the raw elements in the top-level
`merged.json` `versions` array. All other bytes, including whitespace, key
order, escapes and line endings, remain significant. Duplicate JSON keys fail
the check. Regression tests cover formatting-only changes as well as content
changes and allowed version permutations.

* All candidate legs — different runners, links knobs on and off, zstd -16 and
  -18, the query profiler on — wrote the same 16,568 files byte for byte.
* Against master, every file is identical except 80 `merged.json` whose only
  difference is the order of `versions` (E13, below).  Each archive extracts to
  exactly its own exports tree; consumers decode it with default zstd limits.
* The comparison caught two real regressions during the work, both fixed:
  a "parse both refs, retry on failure" fast path in the links loop (upstream
  `Ref()` is not idempotent — `"Nefesh David on Zohar 1:238a"` raises on its
  first call in a process and parses on the second — so the retry wrote 3 rows
  the release drops), and the read-collections file missing from the image.

### Stage times, master vs candidate (run 47221011331, m:ss)

| stage | master | candidate |
|---|---:|---:|
| dump download + extract (E07) | 2:52 | 1:03 |
| runtime setup / pip (E08) | 1:18 | 0:01 |
| mongorestore | 1:33 | 1:36 |
| index pass (E04) | 6:24 | 1:36 |
| links export (E05/E06) | 7:02 | 5:54 |
| schemas (`topics.slug`) | 1:02 | 0:19 |
| compression (E03) | 11:41 | 11:36 |
| container total | 33:33 | 24:11 |

Runner hardware varies a lot: the same `zstd -18` step on identical input took
1,798–3,183 CPU-seconds across legs (the CPU model is now recorded in
`output/provenance/environment.json`), so single wall times are noisy.
Ranges over every unprofiled leg of the three runs: links 3:56–5:56 with the
ref cache and prefetch on vs 8:34–8:41 off; compression 357–425 s at
-16 and 532–721 s at -18 vs 701–1,078 s for master's -19 (including the
2026-12-03 release's 761 s).

### What changed, and why it is equivalent

* **E04 index pass.** Upstream's specs are captured from `ensure_indices()`
  itself and built with one `createIndexes` per collection.  The query profile
  (`mongo_query_profile.py`, 192,513 operations) shows the export reads 13
  collections; `webpages` alone cost 356 s of a 358 s pass and is never read.
  The default `read` set builds every upstream spec on the read collections and
  none elsewhere, so no plan the export runs can change;
  `verify_unread_collections.py` fails the run if anything touched an
  unindexed collection (`$collStats` scans + `$indexStats` accesses).
  The builds run on a client without Sefaria's 300 s socket timeout: master's
  index pass died on it in 2 of 4 unchanged-master benchmark legs.
* **`topics.slug`.** 12,062 `find({slug}).limit(n)` COLLSCANs (39 s profiled).
  Equality on one field without a sort returns the same documents in the same
  order (RecordId) from an index scan as from a WiredTiger collection scan.
* **E05/E06 links.** Projection of the four fields the loop reads; stdlib
  `csv` (byte-identical to `unicodecsv`, tested); a bounded tref→view cache
  (4M entries; the corpus has 3,016,688 distinct refs) in front of upstream's
  60k LRU; a background prefetch of the cursor; mongod's cache 4.5 GB (row work
  433 s → 266 s).  Exactly one `Ref()` per side, in order, as before.
* **E13 determinism.** `merged.json` `versions` was `list(set(...))`, so ~80
  books changed bytes between two runs of the same commit on the same dump;
  it is now in upstream's merge order (`priority` desc, `_id`).  The tar
  stream is sorted with fixed mtime/owner.  One-time churn: those books'
  `merged.json` change once in the next release's changelog.
* **E03 compression.** zstd 1.5.7 (pinned tarball) at -16 with the same
  window/job geometry: +2.8% bytes (~27 MB) vs master's 1.5.5 at -19 for about
  0.45× the CPU (instruction counts on the real corpus); on the runner
  357–425 s vs 701–1,078 s.  Chosen by the maintainer over -18 (+0.13% bytes,
  about 0.7× the CPU, 532–721 s); `SEFARIA_ZSTD_LEVEL=18` restores that.
* **E08/E09/E10/E02/E01, E12/E15/E17/E21/E22**: see README "Tuning knobs",
  "Baked dependencies", "Performance report and provenance" and "Recovering a
  failed publish".

### Considered and not done

* **Restoring only the read collections** — an unrestored collection reads as
  empty instead of failing loudly; the index guard covers the same risk
  without that failure mode.
* **E14 reuse of a previous export** — the weekly input tuple (dump generation,
  Sefaria commit) changes every week, so a hit is essentially only a re-run,
  which E15's checkpoint already covers without recomputing.
* **E16 cross-run image cache / keep-alive** — ≤ ~21 s at stake; restoring
  ~460 MB from the Actions cache costs about the same, and Pillow validation,
  the real cost, cannot be skipped.
* **E19 parallel links export / compact JSON** — workers must each load
  Sefaria's library and re-split 300k-row chunks exactly; the cache + prefetch
  already halve the stage.  Compact JSON would churn every book.
* **E20 remote descriptors instead of read-back** — the default stays a real
  download and byte comparison.

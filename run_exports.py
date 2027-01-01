#!/usr/bin/env python3
"""
Run a narrow Sefaria export tailored to what the SefariaSqlite generator
actually consumes:

  * Only the JSON merged format (drop txt / cltk-full / cltk-flat).
  * Only the Hebrew (`he`) language (skip the English merged pass entirely).
  * Plus links / schemas / TOC.

The cuts are applied at the source (Sefaria's `export_formats` tuple and a
custom `export_all_merged` loop), so we save both disk IO and CPU compared
to running the full upstream export.
"""
import contextlib
import io
import json
import os
import re
import sys
import time
import traceback
from collections import namedtuple
from pathlib import Path

# --- progress and accounting -------------------------------------------------
#
# Run 33987734987 spent 12,759 log lines (42% of the whole job) echoing every
# title twice, and still could not say what happened to 4 of them.  The rules
# here: one bounded progress line per stage instead of one line per item, an
# arithmetic identity in every summary, and a name for everything that did not
# get written.  Nothing upstream prints is discarded — anything we do not
# recognise is replayed verbatim (see `classify_title_output`).

EXPORT_REPORT_DIRNAME = "metadata"
EXPORT_REPORT_FILENAME = "export_report.json"
EXPORT_REPORT_SCHEMA_VERSION = 1

# Set EXPORT_VERBOSE_TITLES=1 to get the old per-title firehose back.
VERBOSE_TITLES_ENV = "EXPORT_VERBOSE_TITLES"

# How many names of one class to spell out in the log before deferring to
# export_report.json, which always carries the complete list.
NAMES_IN_LOG = 30

# The same bound for the per-occurrence `⚠️` lines.  A disk that fills at
# title 1 makes *every* remaining title a write failure, so an unbounded line
# per occurrence is 6,220 lines in the merged pass alone - the log volume E2
# set out to remove, arriving on precisely the run an operator has to read.
# Nothing is lost by the cap: every occurrence is still counted, still named in
# the summary (up to NAMES_IN_LOG) and still complete in export_report.json.
# Only recognised, fully accounted repetition is bounded - upstream chatter we
# do not recognise is still replayed in full by `replay_chatter`.
WARNINGS_IN_LOG = 30


def verbose_titles() -> bool:
    return os.environ.get(VERBOSE_TITLES_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def format_duration(seconds) -> str:
    """`45s` / `9m17s` / `1h02m` — short enough to sit inside a progress line."""
    seconds = int(round(max(0.0, float(seconds))))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def format_progress(done, total, elapsed, counters=None) -> str:
    """One progress line: `  …6400/6474 (98.9%) written=6161 … elapsed 45s eta ~1s`.

    `total` may be 0/None when the stage cannot count its work up front; the
    line then drops the percentage and the ETA rather than inventing them.
    """
    if total:
        parts = [f"  …{done}/{total} ({done * 100.0 / total:.1f}%)"]
    else:
        parts = [f"  …{done}"]
    if counters:
        parts.append(" ".join(f"{k}={v}" for k, v in counters.items()))
    parts.append(f"elapsed {format_duration(elapsed)}")
    if total and 0 < done < total:
        parts.append(f"eta ~{format_duration(elapsed * (total - done) / done)}")
    return " ".join(parts)


class ProgressTicker:
    """Fires on the first item, then every `every` items or `seconds` seconds,
    whichever comes first — so a stage is visibly alive from the start without
    costing one log line per item.

    The clock is injectable so the cadence is testable without sleeping.
    """

    def __init__(self, total, every=100, seconds=60.0, clock=time.monotonic):
        self.total = total or 0
        self.every = max(1, int(every))
        self.seconds = float(seconds)
        self._clock = clock
        self.started = clock()
        self._last_at = self.started
        self._last_done = 0
        self._fired = False

    @property
    def elapsed(self) -> float:
        return self._clock() - self.started

    def due(self, done) -> bool:
        if not self._fired:
            return True
        if done - self._last_done >= self.every:
            return True
        return (self._clock() - self._last_at) >= self.seconds

    def tick(self, done, counters=None, force=False):
        """The line to print, or None when it is not time for one yet.

        `force` closes a stage at 100% without repeating a tick that already
        reported that same count.
        """
        if force:
            if self._fired and self._last_done == done:
                return None
        elif not self.due(done):
            return None
        now = self._clock()
        self._fired = True
        self._last_at = now
        self._last_done = done
        return format_progress(done, self.total, now - self.started, counters)

    def next_count(self) -> int:
        """The smallest `done` at which the count rule alone makes `due` true.

        Lets a hot loop skip `tick` (and the clock read inside `due`) on rows
        that cannot be due by count, checking the clock rule only now and then.
        """
        return self._last_done + self.every if self._fired else 1


def format_named(label, names, limit=NAMES_IN_LOG) -> str:
    """`   252 no_he_version: A, B, … and 222 more` — bounded, never silent.

    The tail is counted rather than dropped, and export_report.json carries the
    whole list, so "which books fell out this week" is always answerable.
    """
    if not names:
        return ""
    line = f"   {len(names)} {label}: " + ", ".join(str(n) for n in names[:limit])
    if len(names) > limit:
        line += f" … and {len(names) - limit} more (see {EXPORT_REPORT_FILENAME})"
    return line


def print_named(counts, names, order) -> None:
    for label in order:
        if counts.get(label):
            line = format_named(label, names.get(label, []))
            if line:
                print(line, flush=True)


# Per-stage budget for the repeated `⚠️` lines; `kind` is the class the line
# belongs to, so one pathological class cannot silence another.
_warning_budget = {}


def reset_warning_budget() -> None:
    _warning_budget.clear()


def warn_capped(kind, message) -> None:
    """`print` for a per-occurrence warning, bounded by `WARNINGS_IN_LOG`."""
    seen = _warning_budget.get(kind, 0) + 1
    _warning_budget[kind] = seen
    if seen <= WARNINGS_IN_LOG:
        print(message, flush=True)
    elif seen == WARNINGS_IN_LOG + 1:
        print(f"   … further {kind} warnings are not repeated; every one is "
              f"counted in the summary and named in {EXPORT_REPORT_FILENAME}",
              flush=True)


TitleChatter = namedtuple("TitleChatter", "versions outcome reason residual")

_VERSIONS_RE = re.compile(r"^(\d+) versions in \w+$")


def classify_title_output(title, captured) -> TitleChatter:
    """Split upstream's per-title chatter into facts, and keep the rest.

    `sefaria.export.prepare_text_for_export` prints the title it is about to
    prepare and then, on two paths, returns None:

      * `Skipping <title> - <error>` when `library.get_index` raised;
      * **nothing at all** when the index has virtual leaf nodes, which upstream
        drops on the floor silently.

    That silent return is why run 33987734987 wrote 6,216 of the 6,220 titles
    that had a Hebrew version while reporting neither a skip nor an error for
    the other 4.  `write_text_doc_to_disk` has a third one: `Skipping <title> -
    no content`, which returns *after* the caller has already decided the doc
    was good — counted as written today, though nothing reached disk.

    Recognised lines are dropped as duplication (the counters carry them).
    Everything else comes back in `residual` for the caller to replay verbatim.
    """
    versions = None
    outcome = None
    reason = ""
    residual = []
    prefix = f"Skipping {title} - "
    for line in captured.splitlines():
        if not line.strip():
            continue
        match = _VERSIONS_RE.match(line)
        if match:
            versions = int(match.group(1))
            continue
        if line == title:
            continue
        if line.startswith(prefix):
            reason = line[len(prefix):]
            outcome = "no_content" if reason == "no content" else "index_error"
            continue
        residual.append(line)
    return TitleChatter(versions, outcome, reason, residual)


# `sefaria.export.write_text_doc_to_disk` wraps `open()/write()` in
# `except IOError` — which in Python 3 *is* `OSError`, so it swallows ENOSPC,
# EACCES, EROFS, a name the filesystem rejects, everything — hands the message
# to `log_error` and returns None.  The caller cannot tell that apart from a
# successful write, so this one line on stderr is the only evidence that a book
# the report calls `written` has no file on disk.
WRITE_FAILURE_MARKER = "failed to write to disk"


def classify_error_output(captured) -> tuple:
    """Split upstream's stderr into `(write_failure_reason, residual)`.

    Upstream sends more than write failures through `log_error` (a text with no
    "title" key, a schema error), and warnings from anything imported below us
    land on stderr too — so only the line we recognise is turned into an
    outcome; everything else comes back in `residual` to be replayed verbatim,
    exactly as unrecognised stdout is.  Nothing captured is ever dropped.
    """
    reason = ""
    residual = []
    for line in captured.splitlines():
        if not line.strip():
            continue
        if WRITE_FAILURE_MARKER in line and not reason:
            reason = line.strip()
            continue
        residual.append(line)
    return reason, residual


def replay_chatter(title, lines) -> None:
    """Print upstream output we captured but did not account for."""
    for line in lines:
        print(f"  [{title}] {line}", flush=True)


def list_dir_limited(base: str) -> None:
    for root, dirs, files in os.walk(base):
        level = root.replace(base, '').count(os.sep)
        indent = ' ' * 2 * level
        print(f"{indent}{os.path.basename(root)}/")
        subindent = ' ' * 2 * (level + 1)
        for file in files[:10]:
            print(f"{subindent}{file}")
        if len(files) > 10:
            print(f"{subindent}... and {len(files) - 10} more files")
        if level > 2:
            break


# Every title lands in exactly one of these, so the classes sum to the title
# count by construction and the summary can print an identity instead of three
# numbers that happen not to add up.
MERGED_CLASSES = (
    "written",
    "blank_title",      # `distinct` handed back "" / None / a non-string
    "bad_ref",          # Ref(title) raised — not a citable text
    "no_he_version",    # 0 non-copyright Hebrew versions
    "virtual_nodes",    # upstream refuses indexes with virtual leaf nodes
    "index_error",      # library.get_index raised
    "no_content",       # make_json produced nothing; write was a no-op
    "write_failed",     # upstream swallowed an IOError; nothing reached disk
    "errors",
)

# Not skips: the book was supposed to be on disk and is not.  They are kept out
# of `skipped` so the summary cannot dress data loss up as a decision, and they
# end the run non-zero (see `count_write_failures`).
MERGED_FAILING_CLASSES = ("write_failed", "errors")

# Everything that is neither written nor a failure, in the order it is reported.
MERGED_SKIP_CLASSES = tuple(
    c for c in MERGED_CLASSES
    if c != "written" and c not in MERGED_FAILING_CLASSES
)


# --- deterministic merged "versions" -------------------------------------------
#
# Upstream builds merged.json's `versions` as `list(sourceset)` - the iteration
# order of a Python `set` of (versionTitle, versionSource) tuples, which depends
# on the per-process string hash seed.  Measured on the export benchmark (issue
# #8, E13): two runs of the SAME exporter commit over the SAME dump generation
# and Sefaria-Project commit wrote 79 merged.json files with different bytes,
# so every weekly release reported ~80 books as changed that had not changed,
# and SeforimLibrary stored their edition lists in a different order each week.
#
# The set's *contents* are untouched; only its order is fixed, to the order in
# which upstream itself merges the versions: `priority` descending, then `_id`
# - the exact sort of `prepare_merged_text_for_export`'s texts query.  The first
# entry is therefore the version that wins the merge.  A pair the query does not
# return (not expected) sorts after the ranked ones, by its repr, so the order
# never depends on the hash seed either way.


def merged_versions_rank(db, title) -> dict:
    """`{(versionTitle, versionSource): position}` in upstream's merge order."""
    rank = {}
    cursor = db.texts.find(
        {"title": title, "language": "he"},
        {"versionTitle": 1, "versionSource": 1},
    ).sort([["priority", -1], ["_id", 1]])
    for position, text in enumerate(cursor):
        rank.setdefault((text.get("versionTitle"), text.get("versionSource")), position)
    return rank


def order_merged_versions(prepped, title, version_order) -> None:
    """Reorder `prepped["versions"]` in place; single-version docs are left alone."""
    versions = prepped.get("versions")
    if not isinstance(versions, list) or len(versions) < 2:
        return
    rank = version_order(title)
    unranked = len(rank)

    def key(version):
        try:
            position = rank.get(tuple(version), unranked)
        except TypeError:  # an unhashable element: keep it, after the ranked ones
            position = unranked
        return position, repr(version)

    prepped["versions"] = sorted(versions, key=key)


def _export_one_merged_title(ex, ref_cls, title, verbose, version_order=None) -> tuple:
    """Export one title. Returns `(class, detail)` and never raises.

    Upstream's per-title prints are captured rather than streamed: they are the
    42% of the job log that says nothing the counters do not already say.  The
    capture is also the only place that can tell "no Hebrew version" apart from
    "upstream skipped a virtual-node index", which is the accounting hole.
    """
    # `db.texts.find().distinct("title")` hands back raw BSON, so a corrupt or
    # partially restored dump can put a datetime / ObjectId / bytes where a
    # title belongs.  Reject it here, at the one place the shape is first seen:
    # everything downstream (the name lists, export_report.json) is then a
    # string by construction instead of by luck.
    if not isinstance(title, str) or not title:
        if title is not None and not isinstance(title, str):
            warn_capped("non-string title",
                        f"⚠️  non-string title in texts: {title!r} "
                        f"({type(title).__name__}) — not exportable")
        return "blank_title", repr(title)
    try:
        ref_cls(title)
    except Exception:
        return "bad_ref", ""

    buf, errbuf = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(errbuf):
            prepped = ex.prepare_merged_text_for_export(title, lang="he")
            if prepped:
                if version_order is not None:
                    order_merged_versions(prepped, title, version_order)
                ex.write_text_doc_to_disk(prepped)
    except Exception as e:  # pragma: no cover - upstream failure path
        replay_chatter(title, buf.getvalue().splitlines())
        replay_chatter(title, errbuf.getvalue().splitlines())
        print(f"⚠️  {title}: {e}", flush=True)
        return "errors", f"{type(e).__name__}: {e}"

    chatter = classify_title_output(title, buf.getvalue())
    write_error, err_residual = classify_error_output(errbuf.getvalue())
    replay_chatter(title, buf.getvalue().splitlines() if verbose else chatter.residual)
    replay_chatter(title, errbuf.getvalue().splitlines() if verbose else err_residual)

    if write_error:
        # `prepped` is a perfectly good doc; it just never reached the disk.
        warn_capped("write_failed", f"⚠️  {title}: {write_error}")
        return "write_failed", write_error
    if chatter.outcome:
        return chatter.outcome, chatter.reason
    if prepped:
        return "written", ""
    if chatter.versions == 0:
        return "no_he_version", ""
    # Upstream returned None without a word: prepare_text_for_export drops any
    # index whose leaf nodes are virtual (dictionary entries and the like).
    return "virtual_nodes", ""


def run_merged_export_he_only(ex) -> dict:
    """Replacement for `ex.export_all_merged()` — Hebrew only.

    Mirrors the upstream loop (see sefaria/export.py::export_all_merged) but
    drops the English pass to halve the number of slow Mongo lookups and
    skip writes we don't need.
    """
    from sefaria.system.database import db
    from sefaria.model.text import Ref

    reset_warning_budget()
    titles = db.texts.find().distinct("title")
    total = len(titles)
    print(f"📋 {total} distinct titles to export (he only)", flush=True)

    counts = {name: 0 for name in MERGED_CLASSES}
    names = {name: [] for name in MERGED_CLASSES if name != "written"}
    verbose = verbose_titles()
    ticker = ProgressTicker(total)

    for idx, title in enumerate(titles, 1):
        outcome, detail = _export_one_merged_title(
            ex, Ref, title, verbose,
            version_order=lambda t: merged_versions_rank(db, t))
        counts[outcome] += 1
        if outcome != "written":
            names[outcome].append(
                f"{title} ({detail})" if title and detail else (title or detail))
        # Ticked *after* the work, so the last tick can never disagree with the
        # summary the way `written=6215` vs `written=6216` did in run
        # 33987734987.  The counters sum to the N in N/M, always.
        line = ticker.tick(idx, {
            "written": counts["written"],
            "skipped": (idx - counts["written"] - counts["write_failed"]
                        - counts["errors"]),
            "write_failed": counts["write_failed"],
            "errors": counts["errors"],
        }, force=(idx == total))
        if line:
            print(line, flush=True)

    written, errors = counts["written"], counts["errors"]
    write_failed = counts["write_failed"]
    skipped = total - written - write_failed - errors
    # `write_failed=0` is printed on every healthy run on purpose: it is the
    # positive statement that nothing was lost, which "no line at all" cannot
    # make.
    print(f"✅ merged export done in {format_duration(ticker.elapsed)}: "
          f"titles={total} = written={written} + skipped={skipped} "
          f"+ write_failed={write_failed} + errors={errors}")
    print("   skipped breakdown: " + ", ".join(
        f"{c}={counts[c]}" for c in MERGED_SKIP_CLASSES))
    accounted = sum(counts.values())
    if accounted != total:  # pragma: no cover - guards a future refactor
        print(f"⚠️  merged export accounting does not close: "
              f"{accounted} classified of {total}")
    print_named(counts, names, MERGED_SKIP_CLASSES + MERGED_FAILING_CLASSES)
    return {"titles": total, "counts": counts, "names": names}


def _version_text_is_empty(node) -> bool:
    """True when a version's text tree contains no non-whitespace string."""
    if node is None:
        return True
    if isinstance(node, str):
        return not node.strip()
    if isinstance(node, (list, tuple)):
        return all(_version_text_is_empty(child) for child in node)
    if isinstance(node, dict):
        return all(_version_text_is_empty(value) for value in node.values())
    return False


def _version_text_length(node) -> int:
    """How many non-whitespace characters a version's text tree holds."""
    if isinstance(node, str):
        return len("".join(node.split()))
    if isinstance(node, dict):
        node = node.values()
    elif not isinstance(node, (list, tuple)):
        return 0
    return sum(_version_text_length(child) for child in node)


VERSION_CLASSES = (
    "written",
    "empty",            # the version's text tree holds no non-whitespace string
    "no_version_title", # version document without a usable versionTitle
    "duplicate",        # another record of the same edition holds more text
    "bad_ref",          # Ref(title) raised
    "virtual_nodes",    # upstream refuses indexes with virtual leaf nodes
    "index_error",      # library.get_index raised
    "no_content",       # make_json produced nothing; write was a no-op
    "write_failed",     # upstream swallowed an IOError; nothing reached disk
    "errors",
)

VERSION_FAILING_CLASSES = ("write_failed", "errors")

VERSION_SKIP_CLASSES = tuple(
    c for c in VERSION_CLASSES
    if c != "written" and c not in VERSION_FAILING_CLASSES
)


def _unusable_version_title(title) -> bool:
    """True for a raw BSON `title` this pass must drop *and* report.

    Two shapes:

      * an embedded document or array — not even hashable, so left in the
        population dict it ends the stage on the very next line;
      * a falsy non-string (`0`, `False`, `b""`) — the `if title` population
        rule drops it, and `Ref()` could never have made it a text either.

    `None` and `""` are the ordinary missing-title case (the merged pass classes
    them `blank_title` and does not warn about them either).  A *truthy*
    non-string (a `datetime`, `b"Bytes"`) deliberately stays in the population:
    it is counted, and the loop below classes it `bad_ref` under a `str()`-
    coerced name, so `expected_docs` is unchanged by this guard.
    """
    if title is None or isinstance(title, str):
        return False
    return not title or isinstance(title, (dict, list))


def _unusable_title_diagnostic(title, max_chars=500) -> dict:
    """A bounded, JSON-safe record for every excluded BSON title value.

    The report must retain one entry per offending document, including after
    the warning log reaches its cap.  Embedded BSON documents can be very
    large, so retain their type and a deterministic diagnostic representation
    without allowing one corrupt value to make the report unbounded.
    """
    try:
        rendered = repr(title)
    except Exception as exc:  # pragma: no cover - defensive for exotic BSON
        rendered = f"<repr failed: {type(exc).__name__}: {exc}>"
    truncated = len(rendered) > max_chars
    if truncated:
        rendered = rendered[:max_chars] + "…"
    return {
        "type": type(title).__name__,
        "repr": rendered,
        "truncated": truncated,
    }


def run_versions_export_he_only(ex) -> dict:
    """Per-version export for titles with 2+ Hebrew versions.

    merged.json is a per-segment mosaic decided by version `priority`; the
    individual editions (including ones fully shadowed by a higher-priority
    version) are invisible downstream. This pass writes every non-copyright
    Hebrew version of every multi-version title via the stock
    `prepare_text_for_export`, landing as `<versionTitle>.json` next to
    merged.json after `flatten_hebrew_dirs`. Single-version titles are
    skipped: their merged.json IS their only version.
    """
    from sefaria.system.database import db
    from sefaria.model.text import Ref

    reset_warning_budget()
    counts = {}
    records = {}
    unusable_titles = []
    for doc in db.texts.find({"language": "he"}, {"title": 1, "license": 1, "versionTitle": 1}):
        title = doc.get("title")
        if _unusable_version_title(title):
            # Kept out of this pass's population — but named, because a value
            # that is dropped without a word makes a corrupt dump look exactly
            # like a clean one.
            unusable_titles.append(_unusable_title_diagnostic(title))
            warn_capped("unusable title",
                        f"⚠️  unusable title in he texts: {title!r} "
                        f"({type(title).__name__}) — excluded from this pass")
            continue
        if title and not ex.text_is_copyright(doc):
            counts[title] = counts.get(title, 0) + 1
            version_title = doc.get("versionTitle")
            if isinstance(version_title, str):
                records[title, version_title] = records.get((title, version_title), 0) + 1
    if unusable_titles:
        print(f"⚠️  {len(unusable_titles)} he text(s) have a non-scalar title "
              f"(embedded document / array) or a falsy non-string title "
              f"(0, False, b'') and are excluded from this pass",
              flush=True)
    # `key=str`: raw BSON reaches this dict too, and a bare `sorted()` over a
    # mix of str and datetime / int / bytes / ObjectId raises before a single
    # version has been classified - hours into the run, with no report and no
    # name.  Ordering here is cosmetic; a non-string title is still classed and
    # named by the loop below, where `Ref(title)` raises.
    multi = sorted((t for t, n in counts.items() if n > 1), key=str)
    total = sum(counts[t] for t in multi)
    print(f"📋 {len(multi)} titles with 2+ non-copyright Hebrew versions "
          f"(of {len(counts)} titles) → {total} version docs to export", flush=True)

    # Sefaria can hold one edition in several records of the same title and
    # versionTitle (five of a 1911 Ecclesiastes on 2026-12-29). They are one
    # edition with one filename: export the fullest record and name the others.
    # The lowest _id decides a tie, so every run of a dump picks the same one.
    repeated = {key for key, n in records.items() if n > 1}
    fullest = {}
    if repeated:
        titles = sorted({title for title, _ in repeated}, key=str)
        for text in db.texts.find({"language": "he", "title": {"$in": titles}}):
            key = (text.get("title"), text.get("versionTitle"))
            if not isinstance(key[1], str) or key not in repeated or ex.text_is_copyright(text):
                continue
            rank = (-_version_text_length(text.get("chapter")), str(text.get("_id")))
            if key not in fullest or rank < fullest[key]:
                fullest[key] = rank

    tally = {name: 0 for name in VERSION_CLASSES}
    names = {name: [] for name in VERSION_CLASSES if name != "written"}
    copyright_excluded = 0
    verbose = verbose_titles()
    ticker = ProgressTicker(total)
    done = 0
    seen_filenames = set()

    def record(outcome, label):
        tally[outcome] += 1
        if outcome != "written":
            names[outcome].append(label)

    def report_progress(force=False):
        line = ticker.tick(done, {
            "written": tally["written"],
            "skipped": (done - tally["written"] - tally["write_failed"]
                        - tally["errors"]),
            "write_failed": tally["write_failed"],
            "errors": tally["errors"],
        }, force=force)
        if line:
            print(line, flush=True)

    for text in db.texts.find({"language": "he", "title": {"$in": multi}}):
        title = text.get("title")
        if not title or ex.text_is_copyright(text):
            # Copyrighted versions were never part of `total`; count them so the
            # cursor's size is explainable, but keep them out of the identity.
            copyright_excluded += 1
            continue
        done += 1
        # `title` comes straight out of Mongo here too, so every label built
        # from it alone is forced through `str` — the name lists end up in
        # export_report.json, which must stay JSON-serialisable whatever the
        # dump holds.
        version_title = text.get("versionTitle")
        if not isinstance(version_title, str) or not version_title.strip():
            record("no_version_title", str(title))
            print(f"⚠️  {title}: version without versionTitle skipped", flush=True)
            report_progress()
            continue
        try:
            Ref(title)
        except Exception:
            record("bad_ref", str(title))
            report_progress()
            continue

        filename = ex.remove_illegal_file_chars(version_title)
        # A version sanitizing to "merged" would land on merged.json (and the
        # SefariaSqlite generator matches that name case-insensitively); two
        # versions collapsing to one filename would overwrite each other.
        # Both silently corrupt data — abort the run instead.
        if not filename or filename.lower() == "merged":
            raise RuntimeError(
                f"version filename collides with merged.json: {title} / {version_title!r}")
        label = f"{title} / {version_title}"
        kept = fullest.get((title, version_title))
        if kept and str(text.get("_id")) != kept[1]:
            warn_capped("duplicate version", f"⚠️  {label}: repeated record {text.get('_id')} "
                        f"skipped; {kept[1]} holds the most text")
            record("duplicate", label)
            report_progress()
            continue
        key = (title, filename.lower())
        if key in seen_filenames:
            raise RuntimeError(
                f"two versions collapse to the same filename: {title} / {version_title!r}")
        seen_filenames.add(key)

        if _version_text_is_empty(text.get("chapter")):
            record("empty", label)
            report_progress()
            continue

        buf, errbuf = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(errbuf):
                prepped = ex.prepare_text_for_export(text)
                if prepped:
                    ex.write_text_doc_to_disk(prepped)
        except Exception as e:  # pragma: no cover
            replay_chatter(label, buf.getvalue().splitlines())
            replay_chatter(label, errbuf.getvalue().splitlines())
            record("errors", f"{label}: {type(e).__name__}: {e}")
            print(f"⚠️  {label}: {e}", flush=True)
            report_progress()
            continue

        chatter = classify_title_output(title, buf.getvalue())
        write_error, err_residual = classify_error_output(errbuf.getvalue())
        replay_chatter(label, buf.getvalue().splitlines() if verbose else chatter.residual)
        replay_chatter(label, errbuf.getvalue().splitlines() if verbose else err_residual)
        if write_error:
            warn_capped("write_failed", f"⚠️  {label}: {write_error}")
            record("write_failed", f"{label} ({write_error})")
        elif chatter.outcome:
            record(chatter.outcome, f"{label} ({chatter.reason})")
        elif prepped:
            record("written", label)
        else:
            record("virtual_nodes", label)
        report_progress()

    report_progress(force=True)

    written, errors = tally["written"], tally["errors"]
    write_failed = tally["write_failed"]
    skipped = done - written - write_failed - errors
    print(f"✅ versions export done in {format_duration(ticker.elapsed)}: "
          f"docs={done} = written={written} + skipped={skipped} "
          f"+ write_failed={write_failed} + errors={errors}"
          + (f" (+{copyright_excluded} copyrighted, never in scope)"
             if copyright_excluded else ""))
    print("   skipped breakdown: " + ", ".join(
        f"{c}={tally[c]}" for c in VERSION_SKIP_CLASSES))
    if done != total:
        print(f"⚠️  versions export saw {done} non-copyright docs but expected {total}")
    print_named(tally, names, VERSION_SKIP_CLASSES + VERSION_FAILING_CLASSES)
    return {
        "expected_docs": total,
        "docs": done,
        "copyright_excluded": copyright_excluded,
        # Kept outside ``counts`` because these documents were deliberately
        # excluded before the version-pass population identity was formed.
        # Unlike the capped warning stream, this list has one JSON-safe entry
        # per occurrence and is therefore complete in export_report.json.
        "unusable_titles_excluded": {
            "count": len(unusable_titles),
            "items": unusable_titles,
        },
        "counts": tally,
        "names": names,
    }


# Link-visibility bits. Mirrors the three display filters Sefaria applies in
# `get_links()` (sefaria/client/wrapper.py). A side with mask 0 is displayed.
SUPPRESS_ANCHOR_NOT_SEGMENT = 1
SUPPRESS_OTHER_TOO_COARSE = 2
SUPPRESS_WHOLE_PEREK = 4
SUPPRESS_WHOLE_PARASHA = 8

SUPPRESSION_BITS = {
    SUPPRESS_ANCHOR_NOT_SEGMENT: "anchor_not_segment_level",
    SUPPRESS_OTHER_TOO_COARSE: "other_side_too_coarse",
    SUPPRESS_WHOLE_PEREK: "whole_talmud_perek",
    SUPPRESS_WHOLE_PARASHA: "whole_parasha",
}


def _node_depth(oref):
    """`index_node.depth`, or None when the node can't supply one."""
    try:
        return getattr(oref.index_node, "depth", None)
    except Exception:
        return None


def _side_mask(anchor, other, anchor_ref, perek_refs, parasha_refs) -> int:
    """Why Sefaria would refuse to surface this link on `anchor`'s side.

    Each bit is one `continue` in get_links(). Note the second filter measures
    the OTHER side against the OTHER side's own depth, not the anchor's.
    """
    return _side_mask_with_depths(anchor, _node_depth(anchor), other, _node_depth(other),
                                  anchor_ref, perek_refs, parasha_refs)


def _side_mask_with_depths(anchor, depth, other, other_depth,
                           anchor_ref, perek_refs, parasha_refs) -> int:
    """`_side_mask` with both `_node_depth`s already read.

    The links loop computes the two masks of a row from the same two Refs, so
    it reads each side's depth once instead of twice (four `_node_depth` calls
    per row become two). `_node_depth` is a pure read of a plain attribute
    (`index_node` is set in Ref.__init__, `depth` in the node's __init__), so
    reading it once or twice yields the same value. The mask still depends on
    BOTH sides: nothing here is memoised per anchor.
    """
    mask = 0
    if depth is None or len(anchor.sections) != depth:
        mask |= SUPPRESS_ANCHOR_NOT_SEGMENT
    if other_depth is None or len(other.sections) + 1 < other_depth:
        mask |= SUPPRESS_OTHER_TOO_COARSE
    if anchor_ref in perek_refs:
        mask |= SUPPRESS_WHOLE_PEREK
    if anchor_ref in parasha_refs:
        mask |= SUPPRESS_WHOLE_PARASHA
    return mask


# --- legacy link refs ----------------------------------------------------------
#
# Some link documents in Sefaria's mongo still use refs that predate a schema
# change, so Ref() rejects them and the link used to be dropped. Sefaria's own
# fallback (`Ref.instantiate_ref_with_legacy_parse_fallback`) does not help:
# `legacy_ref_data` has no entry for these indexes, and on a partial match it
# returns the WHOLE BOOK, which would anchor the link to the wrong place.
#
# Each rule below was checked against the text, not guessed. A rule is tried
# only after the original ref has failed, and the rewritten ref must still
# parse, so a valid ref is never touched and a wrong rule cannot write a row.
#
# Sefaria's linkers have re-run since some of these schema changes, so a
# rewritten pair can already exist as its own new-form link document. Such a
# row is skipped (`legacy_duplicate`) whatever either row's type: writing it
# would at best collapse into the existing link and at worst show the same
# passage pair twice under two types.
LegacyRefRule = namedtuple("LegacyRefRule", "name pattern replacement")

LEGACY_REF_REWRITES = (
    # The "Seder Eliyahu Zuta" node became the index's untitled default node
    # (depth 2, Perek/Integer; one segment per chapter). 253 links still use the
    # old node, 224 of them from mesorat_hashas.py (2018); 19 of those 253 pairs
    # already exist in the new form, so the rule adds 234. Chapter numbering is
    # unchanged: for 192 of 218 mesorat-hashas rows, chapter N shares a 5-word
    # run with the other side, against 17-27 for chapter N±1 or N±2.
    LegacyRefRule(
        "tanna_debei_eliyahu_zuta_default_node",
        re.compile(r"^Tanna DeBei Eliyahu Zuta, Seder Eliyahu Zuta (?=\d)"),
        "Tanna DeBei Eliyahu Zuta ",
    ),
)


def rewrite_legacy_ref(tref):
    """Return `(new_tref, rule_name)` for a known legacy ref, else None."""
    if not isinstance(tref, str):
        return None
    for rule in LEGACY_REF_REWRITES:
        new_tref, n = rule.pattern.subn(rule.replacement, tref, count=1)
        if n:
            return new_tref, rule.name
    return None


def parse_link_refs(refs, parse, error_cls):
    """Parse both sides of a link, retrying a failed side with a legacy rewrite.

    Returns `(orefs, trefs, rules)`: the parsed Refs, the ref strings to write
    (rewritten where a rule applied) and the names of the rules used. Raises
    `error_cls` when a side fails and no rule rescues it.
    """
    orefs, trefs, rules = [], [], []
    for tref in refs[:2]:
        try:
            orefs.append(parse(tref))
            trefs.append(tref)
        except error_cls:
            rewritten = rewrite_legacy_ref(tref)
            if rewritten is None:
                raise
            new_tref, rule = rewritten
            orefs.append(parse(new_tref))
            trefs.append(new_tref)
            rules.append(rule)
    return orefs, trefs, rules


def new_form_link_exists(links, trefs) -> bool:
    """Whether another link document already joins exactly these two refs.

    One indexed lookup (Sefaria indexes `links.refs`) per rewritten row, which
    is a few hundred per export. Order and type are ignored on purpose.
    """
    return links.find_one({"refs": {"$all": list(trefs)}}, {"_id": 1}) is not None


_TRAILING_ADDRESS = re.compile(r"\s+[\d:ab.\-]+$")


def unparsable_ref_title(tref) -> str:
    """A grouping key for a ref Ref() rejected: the text before the first
    comma, without a trailing address. Good enough to tell 'a shipped book lost
    links' from '133 lexicon headwords' at a glance; not a real title lookup."""
    if not isinstance(tref, str):
        return repr(tref)
    return _TRAILING_ADDRESS.sub("", tref.split(", ", 1)[0]) or tref


def _sefaria_project_sha(project_dir=None) -> str:
    """The exact Sefaria-Project checkout whose helpers produced the masks."""
    import subprocess

    # The Docker entrypoint clones Sefaria beside this script under
    # /app/Sefaria-Project; the process itself runs from /app, which is not a
    # Git checkout. Never derive provenance from the caller's working dir.
    cwd = project_dir or Path(__file__).resolve().parent / "Sefaria-Project"
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=cwd, text=True, stderr=subprocess.STDOUT
        ).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"cannot resolve Sefaria-Project commit at {cwd}: {exc}") from exc
    if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
        raise RuntimeError(f"invalid Sefaria-Project commit returned by git: {sha!r}")
    return sha


def format_category_timings(cat_seconds, cat_rows, top=5) -> str:
    """`Talmud 3m51s/1804233 rows · Tanakh 1m38s/…` — slowest categories first.

    557s of `export_links` printed nothing between its two banner lines in run
    33987734987; if it doubles there has to be somewhere to look first.
    """
    if not cat_seconds:
        return ""
    ranked = sorted(cat_seconds.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
    return " · ".join(
        f"{cat} {format_duration(secs)}/{cat_rows.get(cat, 0)} rows"
        for cat, secs in ranked
    )


LINKS_CSV_HEADER = (
    "Citation 1",
    "Citation 2",
    "Conection Type",
    "Text 1",
    "Text 2",
    "Category 1",
    "Category 2",
    "Char Level Data 1",
    "Char Level Data 2",
    "Suppression Mask 1",
    "Suppression Mask 2",
)

# Upstream's chunking: a new links{N}.csv every 300,000 link *documents*,
# skipped ones included, so the boundaries are a function of the cursor
# position alone.
LINKS_DOCS_PER_FILE = 300000

# A tuple, not a set, on purpose: `type` is raw BSON, and set membership would
# raise on an unhashable value where tuple membership compares with `==`.
_COMMENTARY_TYPES = ("commentary", "Commentary", "targum", "Targum")

# The progress ticker's time check costs a clock read; it is made once every
# this many rows instead of on every one of 5.2M. At the measured ~12k rows/s
# that is a check every ~0.1 s against a 60 s cadence. The count-based ticks
# (every 10%) still land on exactly the same rows.
_PROGRESS_CLOCK_EVERY = 1024

_ROW_SKIPPED = object()

# Tuning knobs. Each one changes how fast the rows arrive, never which rows or
# in which order (see the equivalence tests in test_links_export_equivalence.py
# and the export benchmark, whose legs with and without them wrote the same
# 16,568 files byte for byte).
#
# Defaults measured on GitHub runners (export benchmark run 47202654138, same
# dump generation and Sefaria-Project commit on every leg):
#   cache 0, prefetch 0           links 514-521 s (fetch 80-84 s, rows 433-434 s)
#   cache 4,000,000 + prefetch    links 250 s (fetch 6 s, rows 243 s),
#     100,000                     exporter peak RSS 2.7 GiB instead of 1.7 GiB
# The cache keeps one small view per distinct ref string; the corpus has
# 3,016,688 of them, so 4M never evicts.  The prefetch thread overlaps mongod's
# cursor work with the row loop.  `0` switches either off.
LINKS_REF_CACHE_DEFAULT = 4_000_000
LINKS_PREFETCH_DEFAULT = 100_000
LINKS_BATCH_SIZE_ENV = "SEFARIA_LINKS_BATCH_SIZE"
LINKS_REF_CACHE_ENV = "SEFARIA_LINKS_REF_CACHE"
LINKS_PREFETCH_ENV = "SEFARIA_LINKS_PREFETCH_DOCS"

# Bounds for the knobs: a typo must fail the stage at its first line rather
# than run 5.2M rows with a nonsense value.
_BATCH_SIZE_RANGE = (0, 1_000_000)   # 0 = the driver's default batching
_REF_CACHE_RANGE = (0, 5_000_000)
_PREFETCH_RANGE = (0, 2_000_000)   # documents held ahead of the loop


def env_int(name, default, bounds) -> int:
    """An integer knob from the environment, or `default` when unset/empty."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name}={raw!r} is not an integer") from None
    low, high = bounds
    if not low <= value <= high:
        raise RuntimeError(f"{name}={value} is outside [{low}, {high}]")
    return value


class _RefView:
    """The four attributes of a Ref the links loop reads, and nothing else.

    Every one is a plain instance attribute Ref.__init__ always sets
    (sefaria/model/text.py: `index`, `book`, `sections`, `index_node`), so a
    view taken right after `Ref(tref)` returns exactly what the Ref would
    later. `__slots__` makes any other attribute an AttributeError: if the
    loop ever starts reading something new, it fails loudly instead of
    silently diverging from an uncached Ref.
    """

    __slots__ = ("book", "index", "index_node", "sections")

    def __init__(self, oref):
        self.book = oref.book
        self.index = oref.index
        self.index_node = oref.index_node
        self.sections = oref.sections


def cached_ref_parser(ref_cls, max_entries):
    """`ref_cls`, or a bounded tref -> _RefView cache in front of it.

    Sefaria's own Ref cache is an LRU of whole Ref objects capped at 60,000
    entries (RefCacheType, REF_CACHE_LIMIT_KEY default); the links export asks
    it for ~10.4M refs, about half of them in random order (side 2 of a cursor
    sorted on refs.0), so it evicts and re-parses the same strings. A view is a
    few pointers, so many more of them fit in the same memory.

    Equivalence: for one tref string, Ref() returns a Ref whose four viewed
    attributes depend only on the string (Sefaria's own cache hands back an
    object built from a *different* string with the same normal form, which
    has the same node, sections and index). Only successful parses are cached,
    so a failing tref raises from `ref_cls` every time, exactly as before. Only
    non-empty `str` keys are cached: anything else is raw BSON that goes
    straight to `ref_cls` and fails (or not) exactly as it did.

    Bounded: when the cache holds `max_entries` views it is emptied and starts
    over. Which entries survive changes only how often `ref_cls` runs, never
    what the loop sees.
    """
    if max_entries <= 0:
        return ref_cls
    cache = {}
    get = cache.get

    def parse(tref):
        if type(tref) is not str or not tref:
            return ref_cls(tref)
        view = get(tref)
        if view is None:
            view = _RefView(ref_cls(tref))
            if len(cache) >= max_entries:
                cache.clear()
            cache[tref] = view
        return view

    parse.cache = cache
    return parse


def _open_links_csv(path, number):
    """links{N}.csv, opened for the stdlib csv writer.

    Byte-identical to unicodecsv over a binary file: on Python 3 unicodecsv is
    `csv.writer(excel)` writing through a wrapper that encodes every write as
    UTF-8 (strict), which is what a UTF-8 text file with newline='' does —
    pinned by test_links_export_equivalence.CsvEncoderEquivalenceTest.
    """
    return open(os.path.join(path, f"links{number}.csv"), "w",
                encoding="utf-8", newline="", buffering=1 << 20)


class _LinksTiming:
    """Where the links stage's wall time goes, cheaply.

    Two clock reads per row — the same number the old per-row category timer
    took — split each row's time into *waiting on the cursor* (getMore round
    trip + BSON decode, in `next()`) and *processing* (parse, masks, CSV);
    the old `cat_seconds` started after the fetch, so it could not see the
    former at all (issue #8, E02).
    """

    __slots__ = ("fetch", "process", "skipped", "aggregates", "sidecar", "total")

    def __init__(self):
        self.fetch = 0.0
        self.process = 0.0
        self.skipped = 0.0
        self.aggregates = 0.0
        self.sidecar = 0.0
        self.total = 0.0

    def as_dict(self) -> dict:
        return {name: round(getattr(self, name), 3) for name in self.__slots__}


_PREFETCH_CHUNK_DOCS = 1024


def iter_prefetched(cursor, ahead_docs):
    """Iterate `cursor` with up to ~`ahead_docs` documents fetched ahead on a thread.

    The cursor is driven by a single background thread, so pymongo still sees
    one sequential consumer; documents are handed over in fetch order through
    a bounded FIFO, so the main thread sees exactly the sequence it would have
    seen, while the next getMore (mongod's IXSCAN+FETCH, the network) overlaps
    with the row processing. An exception on the thread is re-raised in the
    caller at the position it happened; `close()` (or abandoning the
    generator) stops the thread.

    Sized in documents, not batches: the next getMore can only start once the
    loop has drained the queue below `ahead_docs`, so to hide a server batch
    the queue must hold about as many documents as mongod needs time to fetch
    one batch. Documents cross the thread boundary in chunks of
    `_PREFETCH_CHUNK_DOCS`, one queue operation per chunk rather than per row.
    """
    import queue
    import threading

    if ahead_docs <= 0:
        yield from cursor
        return

    handoff = queue.Queue(maxsize=max(1, -(-ahead_docs // _PREFETCH_CHUNK_DOCS)))
    stop = threading.Event()
    done = object()
    chunk_docs = _PREFETCH_CHUNK_DOCS

    def put(item) -> bool:
        while not stop.is_set():
            try:
                handoff.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def pump():
        chunk = []
        try:
            for doc in cursor:
                chunk.append(doc)
                if len(chunk) >= chunk_docs:
                    if not put(chunk):
                        return
                    chunk = []
            if chunk and not put(chunk):
                return
            put(done)
        except BaseException as exc:  # handed to the consumer, never lost
            # The documents fetched before the failure first, so the caller
            # fails at exactly the position a plain loop would have.
            if chunk and not put(chunk):
                return
            put(exc)
        finally:
            # The thread that drove the cursor ends it, on every path.
            close = getattr(cursor, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:  # pragma: no cover - best effort on teardown
                    pass

    worker = threading.Thread(target=pump, name="links-prefetch", daemon=True)
    worker.start()
    try:
        while True:
            item = handoff.get()
            if item is done:
                return
            if isinstance(item, BaseException):
                raise item
            yield from item
    finally:
        stop.set()
        worker.join(timeout=5)


def run_links_export_extended() -> dict:
    """Replacement for `ex.export_links()` — adds word-level anchor fields.

    Mirrors the upstream loop (see sefaria/export.py::export_links) — same
    file naming, chunking, column order and aggregate files — but appends
    two columns the upstream export drops on the floor:

      * `Char Level Data 1/2` — JSON dict per ref side with
        startChar/endChar (or startWord/endWord for Tanakh verses) plus the
        versionTitle+language the offsets were computed against
        (mongo `links.charLevelData`).

    (`highlightedWords` is intentionally NOT exported: the 2026-07-02 run
    showed zero populated documents, so the column would be dead weight.)

    Consumers that index columns by header name are unaffected by the
    trailing additions.

    Every output byte and counter is pinned against the implementation at
    1e8c730 by test_links_export_equivalence.py; the speedups here change how
    fast rows arrive and are processed, never which rows or in which order.
    """
    import csv
    import hashlib
    import json
    from collections import Counter

    from sefaria.helper.text import get_parasha_ref_set, get_talmud_perek_ref_set
    from sefaria.model.text import Ref
    from sefaria.system.database import db
    from sefaria.system.exceptions import InputError

    from links_query import (
        LINKS_EXPORT_FILTER,
        LINKS_EXPORT_PROJECTION,
        LINKS_EXPORT_SORT,
    )

    # Knobs first: a bad value fails here, before 5.2M rows, not after.
    batch_size = env_int(LINKS_BATCH_SIZE_ENV, 0, _BATCH_SIZE_RANGE)
    ref_cache_entries = env_int(LINKS_REF_CACHE_ENV, LINKS_REF_CACHE_DEFAULT, _REF_CACHE_RANGE)
    prefetch_docs = env_int(LINKS_PREFETCH_ENV, LINKS_PREFETCH_DEFAULT, _PREFETCH_RANGE)

    # Authoritative sets, straight from Sefaria's own helpers. Hoisted out of
    # the row loop: they are lru_cached but this runs millions of times.
    perek_refs = get_talmud_perek_ref_set()
    parasha_refs = get_parasha_ref_set()
    print(f"Link visibility: {len(perek_refs)} perek refs, {len(parasha_refs)} parasha refs")
    suppressed_by_side_and_bit = Counter()
    suppressed_sides = Counter()

    export_base = os.environ["SEFARIA_EXPORT_PATH"]

    links_by_book = Counter()
    links_by_book_without_commentary = Counter()
    field_counts = Counter()
    cat_seconds = Counter()
    cat_rows = Counter()
    unparsable_refs = []
    unparsable_by_title = Counter()
    rewritten_by_rule = Counter()

    path = os.path.join(export_base, "links")
    os.makedirs(path, exist_ok=True)

    def dumps(value) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    # Cheap (it reads collection metadata, not documents) and only used to put
    # a denominator and an ETA on a stage that ran 9m17s in silence.
    try:
        total_links = int(db.links.estimated_document_count())
    except Exception:  # pragma: no cover - driver/permission dependent
        total_links = 0
    print(f"Exporting links (extended): {total_links or 'an unknown number of'} "
          f"link documents...", flush=True)
    print(f"   cursor: projection={sorted(LINKS_EXPORT_PROJECTION)} "
          f"batch_size={batch_size or 'driver default'} "
          f"prefetch={prefetch_docs or 'off'} "
          f"ref_cache={ref_cache_entries or 'off'}", flush=True)
    # Every 10% of the collection or every 60s, whichever lands first.
    ticker = ProgressTicker(total_links,
                            every=max(1, total_links // 10) if total_links else 10 ** 9,
                            seconds=60.0)

    parse = cached_ref_parser(Ref, ref_cache_entries)
    perf_counter = time.perf_counter
    timing = _LinksTiming()
    stage_started = perf_counter()

    link_file_number = 0
    csvfile = None
    writer = None
    writerow = None
    seen = 0
    written = 0
    chunk_left = 0
    next_tick = 1  # the first row always ticks

    def report_progress(force=False):
        nonlocal next_tick
        line = ticker.tick(seen, {
            "written": written,
            "charLevelData": field_counts["charLevelData"],
            "unparsable": field_counts["refs_unparsable"],
            "malformed": field_counts["refs_malformed"] + field_counts["charLevelData_malformed"],
        }, force=force)
        if line:
            print(line, flush=True)
        next_tick = ticker.next_count()

    cursor = db.links.find(LINKS_EXPORT_FILTER, LINKS_EXPORT_PROJECTION,
                           sort=LINKS_EXPORT_SORT)
    if batch_size:
        cursor = cursor.batch_size(batch_size)
    rows = iter_prefetched(cursor, prefetch_docs)
    try:
        row_done = perf_counter()
        for link in rows:
            row_started = perf_counter()
            timing.fetch += row_started - row_done
            seen += 1
            if not chunk_left:
                if csvfile is not None:
                    csvfile.close()
                csvfile = _open_links_csv(path, link_file_number)
                writer = csv.writer(csvfile)
                writerow = writer.writerow
                writerow(LINKS_CSV_HEADER)
                link_file_number += 1
                chunk_left = LINKS_DOCS_PER_FILE
            chunk_left -= 1

            # Stays the sentinel unless the row is written (a category itself
            # may be any BSON value, None included).
            category = _ROW_SKIPPED
            # A malformed link document (missing/short refs) must not kill a
            # 50-minute export run — skip it, but keep it visible in the summary.
            refs = link.get("refs")
            if not isinstance(refs, list) or len(refs) < 2:
                field_counts["refs_malformed"] += 1
                print(f"⚠️  malformed refs on link {link.get('_id')}: {refs!r}")
            else:
                try:
                    # Exactly one Ref() per side, in order, as before issue #8.
                    # Not a "parse both, then retry through parse_link_refs"
                    # fast path: upstream Ref() is not idempotent. The export
                    # benchmark (run 47211307620) found refs whose FIRST
                    # Ref() in a process raises InputError and whose second
                    # succeeds (e.g. "Nefesh David on Zohar 1:238a"), so a
                    # retry turned 3 rows the release drops into written rows
                    # and changed links14.csv, both aggregates and the report.
                    (oref1, oref2), (tref1, tref2), rules = parse_link_refs(
                        refs, parse, InputError)
                except InputError:
                    # Upstream drops these on the floor.  Keep the count and every pair
                    # (a few hundred), grouped by the side that failed, so a shipped
                    # book losing links is not hidden behind alphabetically-first
                    # lexicon headwords.
                    field_counts["refs_unparsable"] += 1
                    unparsable_refs.append(f"{refs[0]} ↔ {refs[1]}")
                    for tref in refs[:2]:
                        try:
                            parse_link_refs([tref], parse, InputError)
                        except InputError:
                            unparsable_by_title[unparsable_ref_title(tref)] += 1
                    oref1 = None
                if oref1 is not None and rules:
                    # Counted per link document: by_rule counts a document once per
                    # rule even when both of its sides were rewritten; `sides` counts
                    # the rewritten ref strings.
                    field_counts["refs_rewritten"] += 1
                    field_counts["refs_rewritten_sides"] += len(rules)
                    rewritten_by_rule.update(set(rules))
                    if new_form_link_exists(db.links, (tref1, tref2)):
                        field_counts["legacy_duplicate"] += 1
                        oref1 = None
                if oref1 is not None:
                    char_level = link.get("charLevelData")
                    char_cells = ("", "")
                    if isinstance(char_level, list) and len(char_level) == 2:
                        char_cells = (dumps(char_level[0]), dumps(char_level[1]))
                        field_counts["charLevelData"] += 1
                    elif char_level is not None:
                        field_counts["charLevelData_malformed"] += 1
                        print(f"⚠️  malformed charLevelData on {link['refs']}: {char_level!r}")

                    # Per-side visibility, decided here because this is the only place the
                    # TermSet, index_node depths and both Refs exist together. Each mask
                    # reads BOTH sides; only the depth reads are shared.
                    depth1 = _node_depth(oref1)
                    depth2 = _node_depth(oref2)
                    mask1 = _side_mask_with_depths(oref1, depth1, oref2, depth2,
                                                   tref1, perek_refs, parasha_refs)
                    mask2 = _side_mask_with_depths(oref2, depth2, oref1, depth1,
                                                   tref2, perek_refs, parasha_refs)
                    if mask1:
                        suppressed_sides[1] += 1
                        for bit, name in SUPPRESSION_BITS.items():
                            if mask1 & bit:
                                suppressed_by_side_and_bit[(1, name)] += 1
                    if mask2:
                        suppressed_sides[2] += 1
                        for bit, name in SUPPRESSION_BITS.items():
                            if mask2 & bit:
                                suppressed_by_side_and_bit[(2, name)] += 1

                    link_type = link.get("type", "")
                    index1 = oref1.index
                    category = index1.categories[0]
                    index2 = oref2.index
                    writerow((
                        tref1,
                        tref2,
                        link_type,
                        oref1.book,
                        oref2.book,
                        category,
                        index2.categories[0],
                        char_cells[0],
                        char_cells[1],
                        mask1,
                        mask2,
                    ))

                    # `tuple(sorted([a, b]))` for two items, without the list:
                    # sorted() swaps exactly when `b < a` (a two-element run).
                    title1 = index1.title
                    title2 = index2.title
                    book_link = (title2, title1) if title2 < title1 else (title1, title2)
                    links_by_book[book_link] += 1
                    if link_type not in _COMMENTARY_TYPES:
                        links_by_book_without_commentary[book_link] += 1
                    written += 1
                    cat_rows[category] += 1

            row_done = perf_counter()
            if category is _ROW_SKIPPED:
                timing.skipped += row_done - row_started
            else:
                cat_seconds[category] += row_done - row_started
            if seen >= next_tick or not seen & (_PROGRESS_CLOCK_EVERY - 1):
                report_progress()
                row_done = perf_counter()
    finally:
        rows.close()

    report_progress(force=True)
    field_counts["written"] = written

    if csvfile is not None:
        csvfile.close()
    timing.process = sum(cat_seconds.values()) + timing.skipped

    def write_aggregate_file(counter, filename):
        with open(os.path.join(path, filename), "w", encoding="utf-8",
                  newline="", buffering=1 << 20) as aggfile:
            agg_writer = csv.writer(aggfile)
            agg_writer.writerow([
                "Text 1",
                "Text 2",
                "Link Count",
            ])
            for link in counter.most_common():
                agg_writer.writerow([
                    link[0][0],
                    link[0][1],
                    link[1],
                ])

    aggregates_started = perf_counter()
    write_aggregate_file(links_by_book, "links_by_book.csv")
    write_aggregate_file(links_by_book_without_commentary, "links_by_book_without_commentary.csv")
    timing.aggregates = perf_counter() - aggregates_started

    # QA sidecar. NOT the source of the decision — that ships per row above —
    # but it lets a consumer verify its own derivation against Sefaria's sets.
    def digest(refs_set) -> str:
        return hashlib.sha256("\n".join(sorted(refs_set)).encode("utf-8")).hexdigest()

    sidecar_started = perf_counter()
    meta_dir = os.path.join(export_base, "metadata")
    os.makedirs(meta_dir, exist_ok=True)
    sefaria_project_sha = _sefaria_project_sha()
    visibility = {
        "schema_version": 1,
        "sefaria_project_sha": sefaria_project_sha,
        "mask_bits": {str(bit): name for bit, name in SUPPRESSION_BITS.items()},
        "counts": {
            "perek_refs": len(perek_refs),
            "parasha_refs": len(parasha_refs),
            "suppressed_side_1": suppressed_sides[1],
            "suppressed_side_2": suppressed_sides[2],
            "suppressed_by_side_and_bit": {
                str(side): {
                    name: suppressed_by_side_and_bit[(side, name)]
                    for name in sorted(SUPPRESSION_BITS.values())
                }
                for side in (1, 2)
            },
        },
        "perek_refs_sha256": digest(perek_refs),
        "parasha_refs_sha256": digest(parasha_refs),
        "perek_refs": sorted(perek_refs),
        "parasha_refs": sorted(parasha_refs),
    }
    with open(os.path.join(meta_dir, "link-visibility-v1.json"), "w", encoding="utf-8") as vf:
        json.dump(visibility, vf, ensure_ascii=False, indent=2, sort_keys=True)
    timing.sidecar = perf_counter() - sidecar_started
    timing.total = perf_counter() - stage_started

    print(f"✅ links export done in {format_duration(ticker.elapsed)}: "
          f"links={seen} = written={field_counts['written']} "
          f"+ refs_unparsable={field_counts['refs_unparsable']} "
          f"+ refs_malformed={field_counts['refs_malformed']} "
          f"+ legacy_duplicate={field_counts['legacy_duplicate']}; "
          f"charLevelData={field_counts['charLevelData']}, "
          f"malformed={field_counts['charLevelData_malformed'] + field_counts['refs_malformed']}")
    timings = format_category_timings(cat_seconds, cat_rows)
    if timings:
        print(f"   slowest categories: {timings}")
    # The whole stage, not just the rows the category timer sees: `fetch` is
    # time blocked in the cursor (getMore + BSON decode; with prefetch on,
    # only the part the background thread could not hide).
    print(f"   ⏱️  links timing: fetch {timing.fetch:.1f}s · rows {timing.process:.1f}s "
          f"(skipped rows {timing.skipped:.1f}s) · aggregates {timing.aggregates:.1f}s · "
          f"sidecar {timing.sidecar:.1f}s · total {timing.total:.1f}s", flush=True)
    if ref_cache_entries:
        print(f"   ref cache: {len(parse.cache)} views held at the end "
              f"(limit {ref_cache_entries})")
    record_stage_detail("links", timing.as_dict())
    if field_counts["refs_rewritten"]:
        print(f"   legacy refs rewritten on {field_counts['refs_rewritten']} links "
              f"({field_counts['refs_rewritten_sides']} sides): written="
              f"{field_counts['refs_rewritten'] - field_counts['legacy_duplicate']}, "
              f"skipped_existing={field_counts['legacy_duplicate']}; by rule "
              + ", ".join(f"{k}={v}" for k, v in sorted(rewritten_by_rule.items())))
    if unparsable_refs:
        print("   unparsable by title: " + ", ".join(
            f"{k}={v}" for k, v in unparsable_by_title.most_common(NAMES_IN_LOG)))
        print(format_named("unparsable refs", unparsable_refs))
    print(f"   visibility: sides suppressed 1={suppressed_sides[1]} 2={suppressed_sides[2]}, "
          f"by side/bit={dict(sorted(suppressed_by_side_and_bit.items()))}, "
          f"sefaria={sefaria_project_sha[:12]}")
    return {
        "links": seen,
        "estimated_documents": total_links,
        "counts": {
            "written": field_counts["written"],
            "refs_unparsable": field_counts["refs_unparsable"],
            "refs_malformed": field_counts["refs_malformed"],
            "legacy_duplicate": field_counts["legacy_duplicate"],
            "charLevelData": field_counts["charLevelData"],
            "charLevelData_malformed": field_counts["charLevelData_malformed"],
        },
        # links = written + refs_unparsable + refs_malformed + legacy_duplicate.
        # Every number here except `sides` counts link documents:
        #   links = written + skipped_existing (skipped_existing is
        #   counts.legacy_duplicate; written is already inside counts.written),
        #   by_rule = documents with at least one side rewritten by that rule,
        #   sides = rewritten ref strings (a document can contribute two).
        "legacy_ref_rewrites": {
            "links": field_counts["refs_rewritten"],
            "written": field_counts["refs_rewritten"] - field_counts["legacy_duplicate"],
            "skipped_existing": field_counts["legacy_duplicate"],
            "sides": field_counts["refs_rewritten_sides"],
            "by_rule": dict(sorted(rewritten_by_rule.items())),
        },
        "unparsable_by_title": dict(unparsable_by_title.most_common()),
        "names": {"refs_unparsable": unparsable_refs},
    }


AUTHORS_EXPORT_FILENAME = "authors.json"


def _author_titles(doc) -> list:
    """The `titles` array of one topic doc, normalized and ordered.

    Sefaria stores every name form a person is known by — including the
    honorific and acronym forms (``רבנו נסים מגירונה (ר"ן)``, ``ראב"ד``) that
    the bare `authors[].he` on a book schema does not carry. Each entry keeps
    its `lang` and `primary` flags so the consumer can pick a form per
    language rather than guessing.

    Primary forms come first, then the rest in a stable order, so two runs over
    the same dump produce byte-identical output.
    """
    raw = doc.get("titles")
    # The dump holds documents that predate schema changes and never went
    # through Topic._normalize(), so nothing about the shape is guaranteed.
    # A malformed one must be skipped, not crash the whole export.
    if not isinstance(raw, list):
        return []
    out = []
    for t in raw:
        if not isinstance(t, dict):
            continue
        text = str(t.get("text") or "").strip()
        if not text:
            continue
        entry = {
            "text": text,
            "lang": str(t.get("lang") or ""),
            "primary": bool(t.get("primary")),
        }
        # Two people can share a name; Sefaria tells them apart with this.
        # Without it the consumer sees two slugs with an identical primaryHe.
        disambiguation = t.get("disambiguation")
        if disambiguation:
            entry["disambiguation"] = str(disambiguation)
        out.append(entry)
    # Dedupe on (text, lang) — the dump does carry repeats.
    seen = set()
    deduped = []
    for t in out:
        key = (t["text"], t["lang"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(t)
    deduped.sort(key=lambda t: (not t["primary"], t["lang"], t["text"]))
    return deduped


def _primary(titles, lang) -> str:
    """The primary title for `lang`, else the first title in that language."""
    for t in titles:
        if t["lang"] == lang and t["primary"]:
            return t["text"]
    for t in titles:
        if t["lang"] == lang:
            return t["text"]
    return ""


def run_authors_export() -> None:
    """Write `exports/authors.json` — every author topic with all its titles.

    The `topics` collection is already in the dump we restore, but nothing
    exported it, so downstream only ever saw the single bare `he` name that
    sits on each book's schema. This is the whole author-name vocabulary:
    slug plus every title form, which is what lets a consumer show
    ``מהר"ם מפאדובה`` instead of ``מאיר בן יצחק קצנלנבוגן``.

    Keyed by slug because that is the identifier a book schema's
    `authors[].slug` already points at.
    """
    from sefaria.system.database import db

    export_base = os.environ.get("SEFARIA_EXPORT_PATH") or os.path.join(
        os.environ.get("GITHUB_WORKSPACE", os.getcwd()), "exports"
    )
    os.makedirs(export_base, exist_ok=True)

    records = []
    cursor = db.topics.find(
        {"subclass": "author"},
        {"slug": 1, "titles": 1, "properties": 1, "_id": 0},
    )
    for doc in cursor:
        slug = (doc.get("slug") or "").strip()
        if not slug:
            continue
        titles = _author_titles(doc)
        if not titles:
            continue
        records.append({
            "slug": slug,
            "primaryHe": _primary(titles, "he"),
            "primaryEn": _primary(titles, "en"),
            "titles": titles,
            **_author_upstream_fields(doc, titles),
        })

    # Sorted here rather than in Mongo: `topics` carries no index after the
    # --noIndexRestore restore, and sorting in Python also breaks the tie
    # between two documents that somehow share a slug.
    records.sort(key=lambda r: (r["slug"], r["primaryHe"], r["primaryEn"]))

    with_he = sum(1 for r in records if r["primaryHe"])

    # Fail loudly, on both ways this can go wrong. No records at all means the
    # dump lacks author topics or the `subclass` marker moved. No Hebrew name on
    # any record is the subtler one: a change to Sefaria's language codes
    # (`he` -> `he-IL`, say) would leave every primaryHe empty while the export
    # still reported success — precisely the silent honorific-stripping this
    # whole step exists to prevent.
    if not records:
        raise RuntimeError(
            "no author topics found in db.topics (subclass='author') — "
            "refusing to write an empty authors.json"
        )
    if not with_he:
        raise RuntimeError(
            f"{len(records)} author topics found but not one has a Hebrew title "
            "(lang='he') — refusing to write an authors.json with no Hebrew names"
        )

    out_path = os.path.join(export_base, AUTHORS_EXPORT_FILENAME)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False, indent=1, sort_keys=False)
        fh.write("\n")

    total_titles = sum(len(r["titles"]) for r in records)
    print(
        f"✅ authors export: {len(records)} author topics "
        f"({with_he} with a Hebrew primary, {total_titles} title forms) -> {out_path}"
    )
    _report_unexported_book_authors(db, {r["slug"] for r in records})


# Fields of kdroidFilter/SefariaExport's authors.json (read by its
# SefariaAuthorTopics), added to each record so both readers can load the file.
AUTHOR_PROPERTIES = (
    "birthYear",
    "birthYearIsApprox",
    "deathYear",
    "deathYearIsApprox",
    "era",
)


def _json_scalar(value):
    """`value` if JSON can hold it as-is, else None (BSON dates, ObjectIds...)."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return None


def _author_upstream_fields(doc, titles) -> dict:
    """`heTitles` and the life data of one author topic, in upstream's shape.

    `heTitles` comes from the normalized `titles`, so it is trimmed, deduped
    and primary-first. Property values are Sefaria's raw `value`.
    """
    properties = doc.get("properties")
    if not isinstance(properties, dict):
        properties = {}
    fields = {"heTitles": [t["text"] for t in titles if t["lang"] == "he"]}
    for name in AUTHOR_PROPERTIES:
        prop = properties.get(name)
        fields[name] = _json_scalar(prop.get("value")) if isinstance(prop, dict) else None
    return fields


def _report_unexported_book_authors(db, exported_slugs) -> None:
    """Name the author slugs books reference that authors.json does not hold.

    Upstream selects topics by `index.authors`, this export by
    `subclass: author`. Logged only, so the selection stays as it is.
    """
    try:
        referenced = {s for s in db.index.distinct("authors") if isinstance(s, str) and s}
    except Exception as exc:  # diagnostic only, never fails the export
        print(f"⚠️  could not list the authors books reference: {exc}")
        return
    missing = sorted(referenced - exported_slugs)
    if missing:
        shown = ", ".join(missing[:NAMES_IN_LOG])
        more = f" … and {len(missing) - NAMES_IN_LOG} more" if len(missing) > NAMES_IN_LOG else ""
        print(f"⚠️  {len(missing)} of {len(referenced)} author slugs that books reference "
              f"are not in {AUTHORS_EXPORT_FILENAME}: {shown}{more}")


VERSIONS_METADATA_FILENAME = "versions.json"

# Fields of kdroidFilter/SefariaExport's versions.json (read by its
# SefariaVersionLicenses to join licenses on (title, versionTitle)).
VERSION_METADATA_FIELDS = (
    "title",
    "versionTitle",
    "versionTitleInHebrew",
    "versionSource",
    "license",
    "actualLanguage",
    "digitizedBySefaria",
)


def run_version_metadata_export() -> None:
    """Write `exports/versions.json`: the metadata of every Hebrew text version.

    merged.json keeps only `[versionTitle, versionSource]` per version and drops
    the license. This dumps the raw records, copyright ones included, so a
    consumer can join them back on (title, versionTitle). Values are as-is (no
    license normalization); a record without a usable string title or
    versionTitle is skipped and named, since no consumer can join it.
    """
    from sefaria.system.database import db

    export_base = os.environ.get("SEFARIA_EXPORT_PATH") or os.path.join(
        os.environ.get("GITHUB_WORKSPACE", os.getcwd()), "exports"
    )
    os.makedirs(export_base, exist_ok=True)

    projection = {field: 1 for field in VERSION_METADATA_FIELDS}
    projection["_id"] = 0
    records, skipped = [], []
    for doc in db.texts.find({"language": "he"}, projection):
        title, version_title = doc.get("title"), doc.get("versionTitle")
        if not (isinstance(title, str) and title and isinstance(version_title, str) and version_title):
            skipped.append(repr((title, version_title))[:200])
            continue
        records.append({field: _json_scalar(doc.get(field)) for field in VERSION_METADATA_FIELDS})
    if skipped:
        print(f"⚠️  {len(skipped)} Hebrew version(s) without a usable title/versionTitle "
              f"left out of {VERSIONS_METADATA_FILENAME}: "
              f"{', '.join(skipped[:NAMES_IN_LOG])}")
    if not records:
        raise RuntimeError(
            "no Hebrew version found in db.texts — "
            f"refusing to write an empty {VERSIONS_METADATA_FILENAME}"
        )
    # The full record breaks ties, so the file is byte-identical across runs.
    records.sort(key=lambda r: (r["title"], r["versionTitle"],
                                json.dumps(r, ensure_ascii=False, sort_keys=True)))

    out_path = os.path.join(export_base, VERSIONS_METADATA_FILENAME)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    licensed = sum(1 for r in records if r["license"])
    print(f"✅ versions metadata export: {len(records)} Hebrew versions "
          f"({licensed} with a license) -> {out_path}")


def build_export_report(merged=None, versions=None, links=None,
                        stages_not_run=(), stage_failed=None) -> dict:
    """The machine-readable half of the accounting.

    The log names at most 30 titles per class; this names all of them, and it
    ships inside the archive (next to link-visibility-v1.json) so a consumer
    asking "which books are missing from this release" has an answer that does
    not require the CI log to still exist.

    Deliberately free of timings and timestamps: the file is hashed into
    manifest.txt, and two runs over the same dump should differ only where the
    data differs.

    A run that stopped early says so instead of looking complete:
    `stages_not_run` names every stage that never started (E21: a lost title
    stops the run before links/schemas/TOC) and `stage_failed` the one that
    raised. Both keys exist only on a failed run, so the report a successful
    run ships is byte-for-byte what it was, and schema_version stays 1: the
    keys are additive, a failed run's report never reaches a release (the
    archive is built only after a zero exit), and no consumer parses it
    (SeforimLibrary, otzaria-library and LinkerToOtzaria do not read it at
    all; release.yml only uploads it as the failure artifact).
    """
    report = {"schema_version": EXPORT_REPORT_SCHEMA_VERSION}
    for name, section in (("merged", merged), ("versions", versions), ("links", links)):
        if section is not None:
            report[name] = section
    if stages_not_run:
        report["stages_not_run"] = list(stages_not_run)
    if stage_failed:
        report["stage_failed"] = stage_failed
    return report


def write_export_report(export_base, report) -> str:
    meta_dir = os.path.join(export_base, EXPORT_REPORT_DIRNAME)
    os.makedirs(meta_dir, exist_ok=True)
    out_path = os.path.join(meta_dir, EXPORT_REPORT_FILENAME)
    # Written through a temp file in the same directory, then `os.replace`:
    # `json.dump` streams, so a disk that fills mid-dump used to leave a
    # truncated file *at the final path* — and release.yml uploads that file as
    # the failure artifact, where "it exists" reads as "it is complete", with
    # the missing tail being exactly the `names.*` lists it is opened for.
    # Either the whole report lands or nothing does.
    tmp_path = out_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            # `default=str` is the guard, not the fix: the classes above force
            # every name through `str` already.  It is here because this call is
            # the last thing a six-hour run does, and a single unserialisable
            # value used to cost the whole cycle — a coerced value is still
            # deterministic for a given dump, so it does not weaken the
            # byte-stability the docstring above promises.
            json.dump(report, fh, ensure_ascii=False, indent=2, sort_keys=True,
                      default=str)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, out_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return out_path


# Both passes declare their own failing classes; the gate counts the union, so a
# class cannot be declared failing above and forgotten here.
FAILING_CLASSES = tuple(
    dict.fromkeys(MERGED_FAILING_CLASSES + VERSION_FAILING_CLASSES))


def count_failing_classes(stats) -> dict:
    """`{"errors": 2}` — one stage's non-zero failing classes, in class order."""
    counts = (stats or {}).get("counts") or {}
    return {c: counts[c] for c in FAILING_CLASSES if counts.get(c)}


def count_write_failures(**sections) -> dict:
    """`{"merged": 2}` — the stages that lost a title, `{}` when none did.

    A lost title is the one outcome the exporter cannot make good on its own:
    `written` would claim a book that is not in the archive, and nothing
    downstream (15_verify_exports.sh counts files, 15a hashes what exists)
    reconciles the two.  So it ends the run non-zero — after the report that
    names every lost title has been written, which is why this is a separate
    check on the stats rather than a raise from inside the loop.

    "Lost" is every class the passes declare failing, not just `write_failed`:
    `errors` is the *unswallowed* half of the same failure (make_json, an
    illegal path, a mkdir that raised something other than an `OSError`), and it
    costs the archive a book just the same.
    """
    lost = {}
    for stage, stats in sections.items():
        failing = count_failing_classes(stats)
        if failing:
            lost[stage] = sum(failing.values())
    return lost


def flatten_hebrew_dirs(export_base: str) -> None:
    """Move the contents of every `.../Hebrew/` directory one level up.

    Sefaria's `make_path` writes to `json/<cat>/<book>/Hebrew/merged.json`.
    The SefariaSqlite generator expects `json/<cat>/<book>/merged.json`, so
    we collapse the language layer in-place.
    """
    import shutil

    targets = []
    for root, dirs, _files in os.walk(export_base):
        for d in dirs:
            if d == "Hebrew":
                targets.append(os.path.join(root, d))

    print(f"📦 Flattening {len(targets)} Hebrew/ directories under {export_base}")
    for src in targets:
        parent = os.path.dirname(src)
        for entry in os.listdir(src):
            shutil.move(os.path.join(src, entry), os.path.join(parent, entry))
        try:
            os.rmdir(src)
        except OSError:
            pass


# --- stage measurement (issue #8, E02) ----------------------------------------
#
# Wall/CPU/peak-RSS per stage, printed as one `⏱️` line and written as JSON
# OUTSIDE exports/ (so nothing measured is hashed into manifest.txt or lands in
# the archive), plus an opt-in cProfile of chosen stages for the benchmark's
# profiled leg. Measuring never fails the export: a perf file that cannot be
# written is a warning.

PERF_DIR_ENV = "SEFARIA_PERF_DIR"            # else $PERF_DIR (entrypoint), else <workspace>/output/performance
PROFILE_DIR_ENV = "SEFARIA_PROFILE_DIR"      # default <workspace>/output/profile
PROFILE_ENV = "SEFARIA_EXPORT_PROFILE"       # e.g. "links" or "merged,links" or "all"
PERF_FILENAME = "run_exports_stages.json"
PROFILE_TOP_N = 50

EXPORT_STAGES = ("authors", "version_metadata", "merged", "versions", "links",
                 "schemas", "toc")
# The stages a lost title stops (E21): everything after the text passes.
STAGES_AFTER_TEXTS = ("links", "schemas", "toc")

# Diagnostic mode: keep exporting after a lost title to collect every other
# failure too. The run still exits 1 and still publishes nothing.
CONTINUE_AFTER_LOSS_ENV = "SEFARIA_EXPORT_CONTINUE_AFTER_LOSS"

_stage_details = {}


def record_stage_detail(stage, detail) -> None:
    """Extra per-stage numbers (e.g. the links fetch/process split) for the perf file."""
    _stage_details[stage] = detail


def env_flag(name) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def profiled_stages() -> frozenset:
    """The stages named in SEFARIA_EXPORT_PROFILE; an unknown name is an error."""
    raw = os.environ.get(PROFILE_ENV, "").strip()
    if not raw:
        return frozenset()
    names = {n.strip() for n in raw.split(",") if n.strip()}
    if "all" in names:
        return frozenset(EXPORT_STAGES)
    unknown = sorted(names - set(EXPORT_STAGES))
    if unknown:
        raise RuntimeError(f"{PROFILE_ENV} names unknown stage(s) {unknown}; "
                           f"valid: {', '.join(EXPORT_STAGES)} or all")
    return frozenset(names)


def _perf_marker():
    """perf_report.mark (the pipeline-wide accounting), or None when absent."""
    try:
        import perf_report
    except Exception:  # not shipped / not importable: our own JSON still exists
        return None
    return getattr(perf_report, "mark", None)


def _max_rss_mib() -> float:
    try:
        import resource
    except ImportError:  # pragma: no cover - not on Linux/macOS
        return 0.0
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports KiB, macOS bytes.
    return rss / (1024.0 * 1024.0) if sys.platform == "darwin" else rss / 1024.0


class StageRecorder:
    """Runs the export stages, timing each and profiling the ones asked for."""

    def __init__(self, perf_dir, profile_dir, profile=frozenset(), export_base=None):
        self.perf_dir = perf_dir
        self.profile_dir = profile_dir
        self.profile = profile
        self.export_base = export_base
        self.stages = {}
        self._mark = _perf_marker()

    def _outside_exports(self, path) -> bool:
        """Never write measurements into the hashed, archived exports tree."""
        if not self.export_base:
            return True
        base = os.path.realpath(self.export_base)
        real = os.path.realpath(path)
        if real == base or real.startswith(base + os.sep):
            print(f"⚠️  refusing to write measurements under the exports tree: {path}",
                  flush=True)
            return False
        return True

    def run(self, name, fn, *args):
        profiler = None
        if name in self.profile:
            import cProfile
            profiler = cProfile.Profile()
        if self._mark:
            self._mark("begin", name)
        wall0 = time.monotonic()
        cpu0 = os.times()
        status = "raised"
        try:
            result = profiler.runcall(fn, *args) if profiler else fn(*args)
            status = "ok"
            return result
        finally:
            cpu1 = os.times()
            entry = {
                "status": status,
                "wall_s": round(time.monotonic() - wall0, 3),
                "user_s": round(cpu1.user - cpu0.user, 3),
                "sys_s": round(cpu1.system - cpu0.system, 3),
                "max_rss_mib_so_far": round(_max_rss_mib(), 1),
            }
            self.stages[name] = entry
            if self._mark:
                self._mark("end", name, status=status, **_stage_details.get(name, {}))
            print(f"⏱️  stage {name}: wall {entry['wall_s']:.1f}s user {entry['user_s']:.1f}s "
                  f"sys {entry['sys_s']:.1f}s max_rss {entry['max_rss_mib_so_far']:.0f} MiB"
                  + ("" if status == "ok" else f" ({status})"), flush=True)
            if profiler is not None:
                self._dump_profile(name, profiler)

    def _dump_profile(self, name, profiler) -> None:
        import pstats
        if not self._outside_exports(self.profile_dir):
            return
        try:
            os.makedirs(self.profile_dir, exist_ok=True)
            stats_path = os.path.join(self.profile_dir, f"{name}.pstats")
            profiler.dump_stats(stats_path)
            text_path = os.path.join(self.profile_dir, f"{name}-top{PROFILE_TOP_N}.txt")
            with open(text_path, "w", encoding="utf-8") as fh:
                for key in ("cumulative", "tottime"):
                    fh.write(f"=== {name}: top {PROFILE_TOP_N} by {key} ===\n")
                    pstats.Stats(profiler, stream=fh).sort_stats(key).print_stats(PROFILE_TOP_N)
            print(f"🔬 profile of {name} written: {stats_path}, {text_path}", flush=True)
        except Exception as exc:  # measuring must never cost the export
            print(f"⚠️  could not write the {name} profile: {type(exc).__name__}: {exc}",
                  flush=True)

    def write(self) -> None:
        if not self._outside_exports(self.perf_dir):
            return
        try:
            os.makedirs(self.perf_dir, exist_ok=True)
            out_path = os.path.join(self.perf_dir, PERF_FILENAME)
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "schema_version": 1,
                    "stages": self.stages,
                    "details": _stage_details,
                    "profiled": sorted(self.profile),
                }, fh, indent=2, sort_keys=True)
                fh.write("\n")
            print(f"⏱️  stage timings written: {out_path}", flush=True)
        except Exception as exc:  # measuring must never cost the export
            print(f"⚠️  could not write stage timings: {type(exc).__name__}: {exc}", flush=True)


def report_lost_titles(lost, by_stage, report_path) -> None:
    """The named lost-title output, identical whichever point the run stopped at."""
    print("\n❌ export incomplete — titles the run meant to write and did "
          "not: " + "; ".join(
              f"{stage} lost {n} ("
              + ", ".join(f"{c}={k}" for c, k
                          in count_failing_classes(by_stage[stage]).items())
              + ")"
              for stage, n in lost.items()))
    print(f"   every lost title is named in {report_path} "
          "under names.<class>")


def main() -> int:
    workspace = os.environ.get('GITHUB_WORKSPACE', os.getcwd())
    proj_dir = os.path.join(workspace, 'Sefaria-Project')
    sys.path.insert(0, os.path.abspath(proj_dir))
    os.chdir(proj_dir)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "sefaria.settings")

    export_base = os.path.join(workspace, 'exports')
    os.environ["SEFARIA_EXPORT_PATH"] = export_base

    print(f"📁 Export base directory: {export_base}")
    print(f"📁 Current working directory: {os.getcwd()}")

    output_base = os.path.join(workspace, "output")
    recorder = StageRecorder(
        os.environ.get(PERF_DIR_ENV, "").strip() or os.environ.get("PERF_DIR", "").strip()
        or os.path.join(output_base, "performance"),
        os.environ.get(PROFILE_DIR_ENV, "").strip() or os.path.join(output_base, "profile"),
        profiled_stages(),
        export_base=export_base,
    )
    continue_after_loss = env_flag(CONTINUE_AFTER_LOSS_ENV)

    import django
    django.setup()

    from django.conf import settings
    print(f"📋 Django SEFARIA_EXPORT_PATH: {getattr(settings, 'SEFARIA_EXPORT_PATH', 'NOT SET')}")

    from sefaria import export as ex

    # Drop txt / cltk-full / cltk-flat formats at the source. This also
    # saves the CPU spent by make_cltk_* on every book.
    print(f"🪓 Restricting export_formats from {[f[0] for f in ex.export_formats]} -> ['json']")
    ex.export_formats = (('json', ex.make_json),)

    merged_stats = versions_stats = links_stats = None
    stage = None
    lost = {}
    stopped_early = False
    try:
        # First, and deliberately: seconds of work that prove the DB is
        # reachable and that Sefaria's author model still looks the way we
        # expect. Failing here costs nothing; failing after the merged /
        # versions / links exports costs hours of runner time for no artifact.
        stage = "authors"
        print(f"\n{'='*60}\n▶️  Running authors export...\n{'='*60}")
        recorder.run(stage, run_authors_export)

        stage = "version_metadata"
        print(f"\n{'='*60}\n▶️  Running versions metadata export (versions.json)...\n{'='*60}")
        recorder.run(stage, run_version_metadata_export)

        stage = "merged"
        print("\n" + "="*60)
        print("▶️  Running merged export (Hebrew + JSON only)")
        print("="*60)
        merged_stats = recorder.run(stage, run_merged_export_he_only, ex)

        stage = "versions"
        print(f"\n{'='*60}\n▶️  Running versions export (multi-version titles, Hebrew + JSON only)\n{'='*60}")
        versions_stats = recorder.run(stage, run_versions_export_he_only, ex)

        # Collapse `json/<cat>/<book>/Hebrew/` -> `json/<cat>/<book>/` to match
        # the layout the SefariaSqlite generator expects.
        flatten_hebrew_dirs(export_base)

        # E21: merged/versions already know whether a title was lost, and
        # nothing after them can make it good. The run used to spend ~9 more
        # minutes on links/schemas/TOC before failing anyway (run
        # 47136540548: links 434 s + schemas 61 s + TOC 1 s); stop here
        # instead, with a report that says which stages never ran.
        lost = count_write_failures(merged=merged_stats, versions=versions_stats)
        stopped_early = bool(lost) and not continue_after_loss
        if stopped_early:
            print(f"\n❌ titles were lost (named below); not running "
                  f"{', '.join(STAGES_AFTER_TEXTS)}. Set {CONTINUE_AFTER_LOSS_ENV}=1 "
                  f"to run them anyway and collect every failure (the run still "
                  f"exits 1).", flush=True)
        else:
            # Nothing writes to json/ any more: the entrypoint starts packing it
            # while the links are exported.
            if not lost and os.environ.get("TEXTS_FINAL"):
                Path(os.environ["TEXTS_FINAL"]).touch()

            stage = "links"
            print(f"\n{'='*60}\n▶️  Running export_links (extended)...\n{'='*60}")
            links_stats = recorder.run(stage, run_links_export_extended)
            print("✅ export_links (extended) completed")

            for stage, fn_name in (("schemas", "export_schemas"), ("toc", "export_toc")):
                print(f"\n{'='*60}\n▶️  Running {fn_name}...\n{'='*60}")
                stage_started = time.monotonic()
                recorder.run(stage, getattr(ex, fn_name))
                print(f"✅ {fn_name} completed in "
                      f"{format_duration(time.monotonic() - stage_started)}")
        stage = None
    except Exception as e:  # pragma: no cover
        print(f"❌ export step failed: {e}")
        traceback.print_exc()
        # Whatever the finished stages already know (every lost title they
        # named) still reaches the failure artifact, with the stage that
        # raised and the ones that never started marked as such.
        if merged_stats is not None or versions_stats is not None:
            try:
                not_run = EXPORT_STAGES[EXPORT_STAGES.index(stage) + 1:] if stage else ()
                report_path = write_export_report(
                    export_base,
                    build_export_report(merged_stats, versions_stats, links_stats,
                                        stages_not_run=not_run, stage_failed=stage),
                )
                print(f"🧾 Partial export report written: {report_path}")
            except Exception as report_exc:
                print(f"⚠️  could not write the partial export report: {report_exc}")
        recorder.write()
        return 1

    # On an early stop the report is still complete for what ran, and says
    # outright which stages did not (no `links` section, no fake success).
    report_path = write_export_report(
        export_base,
        build_export_report(merged_stats, versions_stats, links_stats,
                            stages_not_run=STAGES_AFTER_TEXTS if stopped_early else ()),
    )
    print(f"🧾 Export report written: {report_path}")

    print(f"\n📂 Final layout of {export_base}:")
    if os.path.isdir(export_base):
        list_dir_limited(export_base)

    recorder.write()

    if lost:
        # The same named output whether the run stopped early or, with
        # CONTINUE_AFTER_LOSS, ran every stage first.
        report_lost_titles(lost, {"merged": merged_stats, "versions": versions_stats},
                           report_path)
        return 1

    print("\n✅ All exports completed successfully")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Export accounting and progress reporting.

The bug these pin down: run 33987734987 exported 6,474 distinct titles, said
`written=6216, skipped=2, errors=0`, printed `0 versions in he` 252 times — and
4 titles that *did* have a Hebrew version were neither written, skipped nor
counted as errors.  Upstream's `prepare_text_for_export` returns None without a
word when an index has virtual leaf nodes, and our loop had no branch for that.

The same run spent 12,759 log lines (42% of the whole job) echoing every title
twice, from inside that upstream helper.  So: capture upstream's per-title
chatter, turn it into counters, replay anything unrecognised, and make every
summary an identity that has to add up.

Like test_authors_export.py these run without a Sefaria checkout or a Mongo
instance — the exporter imports `sefaria.*` lazily, so stubs in `sys.modules`
are enough.
"""
import contextlib
import datetime
import errno
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import run_exports
from run_exports import (
    EXPORT_REPORT_DIRNAME,
    EXPORT_REPORT_FILENAME,
    MERGED_CLASSES,
    MERGED_FAILING_CLASSES,
    VERSION_CLASSES,
    VERSION_FAILING_CLASSES,
    WARNINGS_IN_LOG,
    ProgressTicker,
    build_export_report,
    classify_error_output,
    classify_title_output,
    count_failing_classes,
    count_write_failures,
    format_category_timings,
    format_duration,
    format_named,
    format_progress,
    run_merged_export_he_only,
    run_versions_export_he_only,
    write_export_report,
)


class FakeClock:
    """A monotonic clock the test drives by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


# --------------------------------------------------------------------------
# Pure formatting helpers
# --------------------------------------------------------------------------


class DurationTest(unittest.TestCase):
    def test_seconds_minutes_hours(self):
        self.assertEqual("0s", format_duration(0))
        self.assertEqual("45s", format_duration(45.4))
        self.assertEqual("1m00s", format_duration(60))
        self.assertEqual("9m17s", format_duration(557))
        self.assertEqual("20m13s", format_duration(1213))
        self.assertEqual("1h02m", format_duration(3720))

    def test_negative_elapsed_never_leaks_a_minus_sign(self):
        self.assertEqual("0s", format_duration(-3))


class ProgressLineTest(unittest.TestCase):
    def test_line_carries_n_of_m_percent_counters_elapsed_and_eta(self):
        line = format_progress(6400, 6474, 45.0,
                               {"written": 6161, "skipped": 239, "errors": 0})
        self.assertEqual(
            "  …6400/6474 (98.9%) written=6161 skipped=239 errors=0 elapsed 45s eta ~1s",
            line,
        )

    def test_the_final_line_has_no_eta(self):
        line = format_progress(10, 10, 20.0, {"written": 10})
        self.assertIn("100.0%", line)
        self.assertNotIn("eta", line)

    def test_an_uncountable_stage_claims_neither_a_percentage_nor_an_eta(self):
        line = format_progress(500, 0, 30.0)
        self.assertEqual("  …500 elapsed 30s", line)


class ProgressTickerTest(unittest.TestCase):
    def test_next_count_is_where_the_count_rule_fires(self):
        clock = FakeClock()
        ticker = ProgressTicker(1000, every=100, clock=clock)
        self.assertEqual(1, ticker.next_count())
        ticker.tick(1)
        self.assertEqual(101, ticker.next_count())
        for done in range(2, ticker.next_count()):
            self.assertFalse(ticker.due(done))
        self.assertTrue(ticker.due(101))
        clock.now += 61
        self.assertIsNotNone(ticker.tick(150))   # by the clock
        self.assertEqual(250, ticker.next_count())

    def test_the_first_item_always_ticks_so_the_stage_looks_alive(self):
        ticker = ProgressTicker(1000, every=100, seconds=60.0, clock=FakeClock())
        self.assertIsNotNone(ticker.tick(1))

    def test_it_then_ticks_every_n_items(self):
        clock = FakeClock()
        ticker = ProgressTicker(1000, every=100, seconds=60.0, clock=clock)
        ticker.tick(1)
        self.assertIsNone(ticker.tick(50))
        self.assertIsNone(ticker.tick(100))
        self.assertIsNotNone(ticker.tick(101))

    def test_a_slow_stage_still_ticks_on_the_clock(self):
        clock = FakeClock()
        ticker = ProgressTicker(1000, every=100, seconds=60.0, clock=clock)
        ticker.tick(1)
        clock.advance(59)
        self.assertIsNone(ticker.tick(2))
        clock.advance(2)
        self.assertIsNotNone(ticker.tick(3))

    def test_elapsed_comes_off_the_injected_clock(self):
        clock = FakeClock()
        ticker = ProgressTicker(10, clock=clock)
        clock.advance(557)
        self.assertEqual(557.0, ticker.elapsed)


class NamedListTest(unittest.TestCase):
    def test_short_lists_are_printed_whole(self):
        self.assertEqual("   2 skipped: a, b", format_named("skipped", ["a", "b"], limit=30))

    def test_long_lists_are_bounded_and_the_tail_is_counted(self):
        line = format_named("no_he_version", [f"t{i}" for i in range(252)], limit=30)
        self.assertIn("252 no_he_version:", line)
        self.assertIn("t29 ", line)
        self.assertNotIn("t30", line)
        self.assertIn(f"… and 222 more (see {EXPORT_REPORT_FILENAME})", line)

    def test_nothing_to_name_prints_nothing(self):
        self.assertEqual("", format_named("skipped", []))


class CategoryTimingTest(unittest.TestCase):
    def test_slowest_categories_come_first_and_the_list_is_capped(self):
        seconds = {"Talmud": 231.0, "Tanakh": 98.0, "Mishnah": 12.0,
                   "Halakhah": 9.0, "Midrash": 5.0, "Other": 1.0}
        rows = {k: 10 for k in seconds}
        out = format_category_timings(seconds, rows, top=5)
        self.assertTrue(out.startswith("Talmud 3m51s/10 rows · Tanakh 1m38s/10 rows"))
        self.assertNotIn("Other", out)

    def test_no_rows_means_no_line(self):
        self.assertEqual("", format_category_timings({}, {}))


# --------------------------------------------------------------------------
# The accounting hole: telling upstream's silent returns apart
# --------------------------------------------------------------------------


class ClassifyTitleOutputTest(unittest.TestCase):
    def test_the_version_count_and_the_echoed_title_are_recognised(self):
        chatter = classify_title_output("Abarbanel on Amos",
                                        "1 versions in he\nAbarbanel on Amos\n")
        self.assertEqual(1, chatter.versions)
        self.assertIsNone(chatter.outcome)
        self.assertEqual([], chatter.residual)

    def test_a_title_with_no_hebrew_version_is_recognised(self):
        chatter = classify_title_output("Ein Yaakov", "0 versions in he\n")
        self.assertEqual(0, chatter.versions)
        self.assertIsNone(chatter.outcome)

    def test_an_index_lookup_failure_is_recognised_with_its_reason(self):
        chatter = classify_title_output(
            "Jastrow", "2 versions in he\nJastrow\nSkipping Jastrow - no such index\n")
        self.assertEqual("index_error", chatter.outcome)
        self.assertEqual("no such index", chatter.reason)

    def test_a_write_that_produced_nothing_is_recognised(self):
        chatter = classify_title_output(
            "Klein", "1 versions in he\nKlein\nSkipping Klein - no content\n")
        self.assertEqual("no_content", chatter.outcome)

    def test_anything_unrecognised_survives_for_the_caller_to_replay(self):
        chatter = classify_title_output(
            "Genesis", "1 versions in he\nGenesis\nsomething new upstream says\n")
        self.assertEqual(["something new upstream says"], chatter.residual)


class ClassifyErrorOutputTest(unittest.TestCase):
    """stderr is where the swallowed IOError lands, and nowhere else."""

    def test_the_swallowed_write_failure_is_recognised_with_its_errno(self):
        reason, residual = classify_error_output(
            "failed to write to disk: [Errno 28] No space left on device\n")
        self.assertEqual(
            "failed to write to disk: [Errno 28] No space left on device", reason)
        self.assertEqual([], residual)

    def test_clean_stderr_is_not_a_failure(self):
        self.assertEqual(("", []), classify_error_output(""))

    def test_other_stderr_is_replayed_rather_than_swallowed_or_misread(self):
        reason, residual = classify_error_output(
            'text does\'t contain "title": {}\nDeprecationWarning: soon\n')
        self.assertEqual("", reason)
        self.assertEqual(['text does\'t contain "title": {}',
                          "DeprecationWarning: soon"], residual)

    def test_a_write_failure_never_hides_the_rest_of_stderr(self):
        reason, residual = classify_error_output(
            "schemas error on X: boom\n"
            "failed to write to disk: [Errno 13] Permission denied\n")
        self.assertEqual(
            "failed to write to disk: [Errno 13] Permission denied", reason)
        self.assertEqual(["schemas error on X: boom"], residual)


# --------------------------------------------------------------------------
# Fakes for the two per-title loops
# --------------------------------------------------------------------------


class FakeRefError(Exception):
    pass


def fake_ref(title):
    if title.startswith("!bad-ref"):
        raise FakeRefError(title)
    return object()


class FakeExport:
    """Reproduces every print/return path of sefaria.export we depend on.

    Behaviour is driven by the title prefix so a test reads as a list of cases:
      * `!empty`     -> 0 Hebrew versions, upstream returns None
      * `!virtual`   -> versions exist, upstream returns None *silently*
      * `!noindex`   -> upstream prints `Skipping <t> - ...` and returns None
      * `!nocontent` -> the write prints `Skipping <t> - no content`
      * `!wfail`     -> the write hits an IOError upstream swallows: one line on
                       **stderr**, no exception, nothing on disk
      * `!boom`      -> upstream raises
      * `!chatty`    -> upstream prints something we have never seen before
      * `!noisy`     -> upstream writes to stderr *and* the file lands anyway
    """

    def __init__(self):
        self.written = []

    def prepare_merged_text_for_export(self, title, lang="he"):
        if title.startswith("!boom"):
            print("1 versions in he")
            raise RuntimeError("upstream exploded")
        versions = 0 if title.startswith("!empty") else 2
        print(f"{versions} versions in {lang}")
        if versions == 0:
            return None
        print(title)
        if title.startswith("!chatty"):
            print("brand new upstream diagnostic")
        if title.startswith("!noindex"):
            print(f"Skipping {title} - no such index")
            return None
        if title.startswith("!virtual"):
            return None
        return {"title": title, "text": "x"}

    def prepare_text_for_export(self, doc):
        title = doc["title"]
        if title.startswith("!boom"):
            raise RuntimeError("upstream exploded")
        print(title)
        if title.startswith("!noindex"):
            print(f"Skipping {title} - no such index")
            return None
        if title.startswith("!virtual"):
            return None
        return dict(doc)

    def write_text_doc_to_disk(self, doc):
        title = doc["title"]
        if title.startswith("!nocontent"):
            print(f"Skipping {title} - no content")
            return
        if title.startswith("!noisy"):
            # stderr that is not a write failure must not cost us a book.
            sys.stderr.write("schemas error on something else: boom\n")
        if title.startswith("!wfail"):
            # Verbatim `sefaria.export.write_text_doc_to_disk`: the IOError is
            # caught, `log_error` puts one line on stderr, the function returns
            # None and the caller is told nothing.
            sys.stderr.write(
                "failed to write to disk: [Errno 28] No space left on device\n")
            return
        self.written.append(title)

    @staticmethod
    def text_is_copyright(doc):
        return str(doc.get("license", "")).startswith("Copyright")

    @staticmethod
    def remove_illegal_file_chars(name):
        return name.replace("/", "")


class FakeTexts:
    def __init__(self, titles=(), docs=()):
        self._titles = list(titles)
        self._docs = list(docs)

    def find(self, query=None, projection=None):
        query = query or {}
        parent = self

        class Cursor:
            def distinct(self, field):
                return list(parent._titles)

            def __iter__(self):
                matched = []
                for d in parent._docs:
                    titles = query.get("title")
                    if isinstance(titles, dict) and d["title"] not in titles["$in"]:
                        continue
                    if "language" in query and d.get("language") != query["language"]:
                        continue
                    matched.append(d)
                return iter(matched)

        return Cursor()


class SefariaStubMixin:
    def install(self, titles=(), docs=()):
        texts = FakeTexts(titles, docs)
        database = types.ModuleType("sefaria.system.database")
        database.db = types.SimpleNamespace(texts=texts)
        text_mod = types.ModuleType("sefaria.model.text")
        text_mod.Ref = fake_ref
        modules = {
            "sefaria": types.ModuleType("sefaria"),
            "sefaria.system": types.ModuleType("sefaria.system"),
            "sefaria.system.database": database,
            "sefaria.model": types.ModuleType("sefaria.model"),
            "sefaria.model.text": text_mod,
        }
        for name, mod in modules.items():
            self.addCleanup(sys.modules.pop, name, None)
            sys.modules[name] = mod
        return texts

    @staticmethod
    def run_captured(fn, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            stats = fn(*args)
        return stats, buf.getvalue()


# --------------------------------------------------------------------------
# The merged loop
# --------------------------------------------------------------------------


class MergedAccountingTest(SefariaStubMixin, unittest.TestCase):
    TITLES = [
        "Genesis", "Exodus",            # written
        "!empty-a", "!empty-b",         # 0 Hebrew versions
        "!virtual-a",                   # the 4-title hole from run 33987734987
        "!noindex-a",
        "!nocontent-a",
        "!wfail-a",                     # upstream swallowed the IOError
        "!bad-ref-a",
        "",                             # distinct() does hand back blanks
        "!boom-a",
    ]

    def _run(self):
        self.install(titles=self.TITLES)
        return self.run_captured(run_merged_export_he_only, FakeExport())

    def test_every_title_lands_in_exactly_one_class(self):
        stats, _ = self._run()
        self.assertEqual(len(self.TITLES), stats["titles"])
        self.assertEqual(stats["titles"], sum(stats["counts"].values()))
        self.assertEqual(set(MERGED_CLASSES), set(stats["counts"]))

    def test_a_silently_dropped_virtual_node_title_is_its_own_class(self):
        """The whole point: `written + skipped + errors` used to lose these."""
        stats, out = self._run()
        self.assertEqual(1, stats["counts"]["virtual_nodes"])
        self.assertEqual(["!virtual-a"], stats["names"]["virtual_nodes"])
        self.assertIn("virtual_nodes=1", out)

    def test_each_upstream_return_path_is_counted_separately(self):
        stats, _ = self._run()
        counts = stats["counts"]
        self.assertEqual(2, counts["written"])
        self.assertEqual(2, counts["no_he_version"])
        self.assertEqual(1, counts["index_error"])
        self.assertEqual(1, counts["no_content"])
        self.assertEqual(1, counts["bad_ref"])
        self.assertEqual(1, counts["blank_title"])
        self.assertEqual(1, counts["write_failed"])
        self.assertEqual(1, counts["errors"])

    def test_a_write_that_produced_no_content_is_not_reported_as_written(self):
        ex = FakeExport()
        self.install(titles=["!nocontent-a"])
        stats, _ = self.run_captured(run_merged_export_he_only, ex)
        self.assertEqual(0, stats["counts"]["written"])
        self.assertEqual([], ex.written)

    def test_a_swallowed_write_failure_is_not_reported_as_written(self):
        """`prepare()` succeeded, `write()` did not, and nothing raised.

        Before this, `written` was decided by the truthiness of the prepared
        doc, so export_report.json asserted a book that is not in the archive.
        """
        ex = FakeExport()
        self.install(titles=["!wfail-a"])
        stats, out = self.run_captured(run_merged_export_he_only, ex)
        self.assertEqual(0, stats["counts"]["written"])
        self.assertEqual(1, stats["counts"]["write_failed"])
        self.assertEqual([], ex.written)
        self.assertIn("No space left on device", stats["names"]["write_failed"][0])
        self.assertIn("!wfail-a", stats["names"]["write_failed"][0])
        self.assertIn("⚠️  !wfail-a: failed to write to disk", out)
        self.assertIn("1 write_failed: !wfail-a", out)

    def test_a_write_failure_is_not_dressed_up_as_a_skip(self):
        self.install(titles=["!wfail-a"])
        _, out = self.run_captured(run_merged_export_he_only, FakeExport())
        self.assertIn("written=0 + skipped=0 + write_failed=1 + errors=0", out)

    def test_stderr_that_is_not_a_write_failure_costs_nothing_and_is_replayed(self):
        ex = FakeExport()
        self.install(titles=["!noisy-a"])
        stats, out = self.run_captured(run_merged_export_he_only, ex)
        self.assertEqual(1, stats["counts"]["written"])
        self.assertEqual(0, stats["counts"]["write_failed"])
        self.assertEqual(["!noisy-a"], ex.written)
        self.assertIn("[!noisy-a] schemas error on something else: boom", out)

    def test_the_summary_is_an_identity(self):
        stats, out = self._run()
        counts = stats["counts"]
        skipped = (stats["titles"] - counts["written"] - counts["write_failed"]
                   - counts["errors"])
        self.assertIn(
            f"titles={stats['titles']} = written={counts['written']} "
            f"+ skipped={skipped} + write_failed={counts['write_failed']} "
            f"+ errors={counts['errors']}",
            out,
        )

    def test_dropped_titles_are_named_in_the_log(self):
        _, out = self._run()
        self.assertIn("2 no_he_version: !empty-a, !empty-b", out)
        self.assertIn("!noindex-a (no such index)", out)

    def test_the_per_title_chatter_is_gone(self):
        """42% of run 33987734987's log was `N versions in he` plus the title."""
        self.install(titles=["Genesis", "Exodus", "!empty-a", "!virtual-a"])
        _, out = self.run_captured(run_merged_export_he_only, FakeExport())
        self.assertNotIn("versions in he", out)
        self.assertNotIn("\nGenesis\n", out)
        # …but a progress line still says how far the stage got.
        self.assertIn("…1/4 (25.0%)", out)
        self.assertIn("…4/4 (100.0%)", out)

    def test_a_failing_title_still_gets_its_full_upstream_output_replayed(self):
        self.install(titles=["!boom-a"])
        _, out = self.run_captured(run_merged_export_he_only, FakeExport())
        self.assertIn("[!boom-a] 1 versions in he", out)

    def test_an_unrecognised_upstream_line_is_still_printed(self):
        self.install(titles=["!chatty-a"])
        _, out = self.run_captured(run_merged_export_he_only, FakeExport())
        self.assertIn("[!chatty-a] brand new upstream diagnostic", out)

    def test_a_raising_title_is_counted_and_named_with_its_error(self):
        stats, out = self._run()
        self.assertEqual(1, stats["counts"]["errors"])
        self.assertIn("RuntimeError: upstream exploded", stats["names"]["errors"][0])
        self.assertIn("⚠️  !boom-a: upstream exploded", out)

    def test_a_non_string_title_is_accounted_and_named_as_text(self):
        """`texts.distinct("title")` hands back raw BSON from a broken dump."""
        stamp = datetime.datetime(2020, 1, 1)
        self.install(titles=[stamp, "Genesis"])
        stats, out = self.run_captured(run_merged_export_he_only, FakeExport())
        self.assertEqual(2, stats["titles"])
        self.assertEqual(stats["titles"], sum(stats["counts"].values()))
        self.assertEqual(1, stats["counts"]["blank_title"])
        self.assertEqual(1, stats["counts"]["written"])
        self.assertIn("non-string title in texts", out)
        for names in stats["names"].values():
            for name in names:
                self.assertIsInstance(name, str)
        json.dumps(stats["names"])  # a datetime here used to end the run

    def test_losing_every_title_does_not_print_a_line_per_title(self):
        """ENOSPC at title 1 makes every *remaining* title a write failure.

        One line each is 6,220 lines on the merged pass alone — the log volume
        E2 removed, arriving on exactly the run someone has to read.  The cap
        costs no information: the count, the names and the report are whole.
        """
        n = WARNINGS_IN_LOG * 3
        self.install(titles=[f"!wfail-{i}" for i in range(n)])
        stats, out = self.run_captured(run_merged_export_he_only, FakeExport())
        self.assertEqual(n, stats["counts"]["write_failed"])
        warned = [line for line in out.splitlines() if line.startswith("⚠️")]
        self.assertEqual(WARNINGS_IN_LOG, len(warned))
        self.assertIn("further write_failed warnings are not repeated", out)
        self.assertEqual(n, len(stats["names"]["write_failed"]))

    def test_a_dump_full_of_non_string_titles_is_bounded_too(self):
        n = WARNINGS_IN_LOG * 2
        self.install(titles=[datetime.datetime(2020, 1, 1)
                             + datetime.timedelta(days=i) for i in range(n)])
        stats, out = self.run_captured(run_merged_export_he_only, FakeExport())
        self.assertEqual(n, stats["counts"]["blank_title"])
        warned = [line for line in out.splitlines()
                  if line.startswith("⚠️") and "non-string title" in line]
        self.assertEqual(WARNINGS_IN_LOG, len(warned))
        self.assertIn("further non-string title warnings are not repeated", out)

    def test_a_spent_budget_in_one_stage_does_not_silence_the_next(self):
        """The budget is per stage, or a bad merged pass mutes the versions one."""
        self.install(titles=[f"!wfail-{i}" for i in range(WARNINGS_IN_LOG + 5)])
        self.run_captured(run_merged_export_he_only, FakeExport())
        self.install(docs=[{"title": "!wfail-v", "language": "he",
                            "versionTitle": v, "chapter": "x"}
                           for v in ("A", "B")])
        _, out = self.run_captured(run_versions_export_he_only, FakeExport())
        self.assertIn("⚠️  !wfail-v / A: failed to write to disk", out)

    def test_the_last_progress_line_agrees_with_the_summary(self):
        """`written=6215` on the last tick vs `written=6216` in the summary."""
        self.install(titles=[f"t{i}" for i in range(100)])
        stats, out = self.run_captured(run_merged_export_he_only, FakeExport())
        ticks = [ln for ln in out.splitlines() if ln.startswith("  …")]
        self.assertIn("100/100", ticks[-1])
        self.assertIn(f"written={stats['counts']['written']}", ticks[-1])


# --------------------------------------------------------------------------
# The per-version loop
# --------------------------------------------------------------------------


class VersionsAccountingTest(SefariaStubMixin, unittest.TestCase):
    def _docs(self):
        def doc(title, version, chapter="text", license=None):
            d = {"title": title, "language": "he", "versionTitle": version,
                 "chapter": chapter}
            if license:
                d["license"] = license
            return d

        return [
            doc("Genesis", "A"), doc("Genesis", "B"),
            doc("Exodus", "A"), doc("Exodus", "B"),
            doc("Exodus", "C", chapter=["", "  "]),          # empty
            doc("Exodus", "D", license="Copyright 2026"),    # never in scope
            doc("!virtual-a", "A"), doc("!virtual-a", "B"),
            doc("Leviticus", "A"), doc("Leviticus", ""),     # no versionTitle
        ]

    def _run(self):
        self.install(docs=self._docs())
        return self.run_captured(run_versions_export_he_only, FakeExport())

    def test_the_summary_is_an_identity_over_non_copyright_docs(self):
        stats, out = self._run()
        counts = stats["counts"]
        self.assertEqual(stats["docs"], sum(counts.values()))
        self.assertEqual(set(VERSION_CLASSES), set(counts))
        self.assertIn(f"docs={stats['docs']} = written={counts['written']}", out)

    def test_copyrighted_versions_are_counted_but_kept_out_of_the_identity(self):
        stats, out = self._run()
        self.assertEqual(1, stats["copyright_excluded"])
        self.assertIn("copyrighted, never in scope", out)

    def test_empty_and_skipped_versions_are_named(self):
        stats, out = self._run()
        self.assertEqual(["Exodus / C"], stats["names"]["empty"])
        self.assertEqual(["Leviticus"], stats["names"]["no_version_title"])
        self.assertIn("1 empty: Exodus / C", out)

    def test_a_silently_dropped_version_is_its_own_class(self):
        stats, _ = self._run()
        self.assertEqual(2, stats["counts"]["virtual_nodes"])

    def test_the_per_version_title_echo_is_gone(self):
        _, out = self._run()
        self.assertNotIn("\nGenesis\n", out)
        self.assertIn("  …", out)

    def test_the_expected_and_the_seen_document_count_are_reconciled(self):
        stats, out = self._run()
        self.assertEqual(stats["expected_docs"], stats["docs"])
        self.assertNotIn("but expected", out)

    def test_repeated_records_of_one_edition_export_the_fullest_once(self):
        def doc(number, version, chapter):
            return {"_id": number, "title": "Ecclesiastes", "language": "he",
                    "versionTitle": version, "chapter": chapter}

        docs = [doc(5, "A", [["x"], []]), doc(4, "A", [["x y"], ["z"]]), doc(3, "A", [["xy"], ["z"]]),
                doc(2, "A", []), doc(1, "B", [["b"]])]
        for order in (docs, docs[::-1]):
            ex, kept = FakeExport(), []
            prepare = ex.prepare_text_for_export
            ex.prepare_text_for_export = lambda text: kept.append(text["_id"]) or prepare(text)
            self.install(docs=order)
            stats, out = self.run_captured(run_versions_export_he_only, ex)
            self.assertEqual([1, 3], sorted(kept))
            self.assertEqual(3, stats["counts"]["duplicate"])
            self.assertEqual(["Ecclesiastes / A"] * 3, stats["names"]["duplicate"])
            self.assertEqual(stats["docs"], sum(stats["counts"].values()))
            self.assertIn("repeated record 5 skipped; 3 holds the most text", out)

    def test_two_editions_that_share_a_filename_still_stop_the_run(self):
        self.install(docs=[{"_id": n, "title": "Ruth", "language": "he", "versionTitle": v, "chapter": "x"}
                           for n, v in enumerate(("Edition A", "edition a"))])
        with self.assertRaisesRegex(RuntimeError, "same filename"):
            self.run_captured(run_versions_export_he_only, FakeExport())

    @staticmethod
    def _pair(title):
        return [{"title": title, "language": "he", "versionTitle": v,
                 "chapter": "text"} for v in ("A", "B")]

    def test_a_swallowed_write_failure_is_its_own_class_here_too(self):
        """The versions loop had the identical `elif prepped: written` bug."""
        ex = FakeExport()
        self.install(docs=self._pair("!wfail-a"))
        stats, out = self.run_captured(run_versions_export_he_only, ex)
        self.assertEqual(0, stats["counts"]["written"])
        self.assertEqual(2, stats["counts"]["write_failed"])
        self.assertEqual([], ex.written)
        self.assertIn("written=0 + skipped=0 + write_failed=2 + errors=0", out)
        self.assertIn("2 write_failed: !wfail-a / A", out)

    def test_stderr_that_is_not_a_write_failure_costs_no_version(self):
        ex = FakeExport()
        self.install(docs=self._pair("!noisy-a"))
        stats, out = self.run_captured(run_versions_export_he_only, ex)
        self.assertEqual(2, stats["counts"]["written"])
        self.assertEqual(0, stats["counts"]["write_failed"])
        self.assertIn("[!noisy-a / A] schemas error on something else: boom", out)

    def test_a_non_string_title_cannot_end_the_stage_before_it_starts(self):
        """`sorted()` over mixed types, and an unhashable `counts` key.

        Both raise out of the stage *before* the loop that classes a title, so
        neither the class nor the report that names it is ever reached - and
        the merged pass has already spent hours by then.
        """
        docs = self._pair("Genesis") + self._pair(datetime.datetime(2020, 1, 1))
        docs.append({"title": {"k": "v"}, "language": "he",
                     "versionTitle": "A", "chapter": "x"})
        self.install(docs=docs)
        stats, out = self.run_captured(run_versions_export_he_only, FakeExport())
        self.assertEqual(2, stats["counts"]["written"])
        self.assertEqual(2, stats["counts"]["bad_ref"])
        self.assertEqual(stats["docs"], sum(stats["counts"].values()))
        self.assertIn("non-scalar title", out)
        for names in stats["names"].values():
            for name in names:
                self.assertIsInstance(name, str)
        json.dumps(stats["names"])

    def test_a_falsy_non_string_title_is_reported_rather_than_silently_dropped(self):
        """`0` / `False` / `b""` used to enter no class, no name and no warning.

        `if title` dropped them at the population step, so unlike a *truthy*
        non-string they never reached the loop that classes a title `bad_ref` —
        the versions pass looked identical on a clean dump and on one carrying
        six unusable documents.
        """
        docs = self._pair("Genesis")
        for value in (0, False, b""):
            docs.append({"title": value, "language": "he",
                         "versionTitle": "A", "chapter": "x"})
        self.install(docs=docs)
        stats, out = self.run_captured(run_versions_export_he_only, FakeExport())
        self.assertIn("unusable title in he texts: 0 (int)", out)
        self.assertIn("unusable title in he texts: False (bool)", out)
        self.assertIn("unusable title in he texts: b'' (bytes)", out)
        self.assertIn("3 he text(s)", out)
        # …and the pass still closes: they are on neither side of the identity.
        self.assertEqual(2, stats["expected_docs"])
        self.assertEqual(stats["expected_docs"], stats["docs"])
        self.assertEqual(stats["docs"], sum(stats["counts"].values()))
        self.assertEqual(2, stats["counts"]["written"])
        self.assertNotIn("but expected", out)

        excluded = stats["unusable_titles_excluded"]
        self.assertEqual(3, excluded["count"])
        self.assertEqual(
            [
                {"type": "int", "repr": "0", "truncated": False},
                {"type": "bool", "repr": "False", "truncated": False},
                {"type": "bytes", "repr": "b''", "truncated": False},
            ],
            excluded["items"],
        )

    def test_warning_cap_does_not_drop_unusable_titles_from_the_report(self):
        docs = self._pair("Genesis")
        docs.extend(
            {"title": 0.0, "language": "he", "versionTitle": f"bad-{i}",
             "chapter": "x"}
            for i in range(WARNINGS_IN_LOG + 1)
        )
        self.install(docs=docs)
        stats, out = self.run_captured(run_versions_export_he_only, FakeExport())

        excluded = stats["unusable_titles_excluded"]
        self.assertEqual(WARNINGS_IN_LOG + 1, excluded["count"])
        self.assertEqual(WARNINGS_IN_LOG + 1, len(excluded["items"]))
        self.assertTrue(all(item == {
            "type": "float", "repr": "0.0", "truncated": False,
        } for item in excluded["items"]))
        self.assertEqual(WARNINGS_IN_LOG, out.count(
            "unusable title in he texts: 0.0 (float)"))
        self.assertIn("further unusable title warnings are not repeated", out)

        report = build_export_report(versions=stats)
        with tempfile.TemporaryDirectory() as tmp:
            path = write_export_report(tmp, report)
            persisted = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(
            WARNINGS_IN_LOG + 1,
            len(persisted["versions"]["unusable_titles_excluded"]["items"]),
        )

    def test_embedded_title_diagnostics_are_bounded_but_every_occurrence_remains(self):
        docs = self._pair("Genesis") + [
            {"title": {"payload": "x" * 1000}, "language": "he",
             "versionTitle": "A", "chapter": "x"},
            {"title": [], "language": "he", "versionTitle": "B", "chapter": "x"},
        ]
        self.install(docs=docs)
        stats, _ = self.run_captured(run_versions_export_he_only, FakeExport())
        items = stats["unusable_titles_excluded"]["items"]
        self.assertEqual(2, len(items))
        self.assertTrue(items[0]["truncated"])
        self.assertLessEqual(len(items[0]["repr"]), 501)
        self.assertEqual(
            {"type": "list", "repr": "[]", "truncated": False}, items[1])
        json.dumps(stats)

    def test_a_truthy_non_string_title_still_reaches_bad_ref(self):
        """The guard must not quietly swallow what the loop already accounts."""
        self.install(docs=self._pair(b"Bytes"))
        stats, out = self.run_captured(run_versions_export_he_only, FakeExport())
        self.assertEqual(2, stats["expected_docs"])
        self.assertEqual(2, stats["counts"]["bad_ref"])
        self.assertNotIn("unusable title in he texts", out)

    def test_a_non_string_title_never_reaches_the_report_raw(self):
        self.install(docs=self._pair(datetime.datetime(2020, 1, 1)))
        stats, _ = self.run_captured(run_versions_export_he_only, FakeExport())
        self.assertEqual(2, stats["counts"]["bad_ref"])
        for names in stats["names"].values():
            for name in names:
                self.assertIsInstance(name, str)
        json.dumps(stats["names"])


# --------------------------------------------------------------------------
# The report that ships inside the archive
# --------------------------------------------------------------------------


class ExportReportTest(unittest.TestCase):
    def test_the_report_carries_every_section_it_is_given(self):
        report = build_export_report({"titles": 3}, {"docs": 2}, {"links": 1})
        self.assertEqual(1, report["schema_version"])
        self.assertEqual({"titles": 3}, report["merged"])
        self.assertEqual({"docs": 2}, report["versions"])
        self.assertEqual({"links": 1}, report["links"])

    def test_a_missing_section_is_omitted_rather_than_faked(self):
        self.assertNotIn("links", build_export_report({"titles": 3}, {"docs": 2}))

    def test_it_lands_in_metadata_beside_the_link_visibility_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_export_report(tmp, build_export_report({"titles": 3}))
            self.assertEqual(("metadata", EXPORT_REPORT_FILENAME),
                             (Path(path).parent.name, Path(path).name))
            self.assertEqual(3, json.loads(Path(path).read_text(encoding="utf-8"))
                             ["merged"]["titles"])

    def test_hebrew_names_survive_the_round_trip_unescaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = build_export_report({"names": {"empty": ["בראשית"]}})
            path = write_export_report(tmp, report)
            raw = Path(path).read_text(encoding="utf-8")
            self.assertIn("בראשית", raw)

    def test_two_identical_runs_produce_identical_bytes(self):
        """It is hashed into manifest.txt, so key order must not drift."""
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(write_export_report(tmp, build_export_report({"b": 1, "a": 2})))
            first = a.read_bytes()
            b = Path(write_export_report(tmp, build_export_report({"a": 2, "b": 1})))
            self.assertEqual(first, b.read_bytes())

    def test_a_value_json_cannot_serialise_still_produces_a_report(self):
        """The last act of a six-hour run must not be a TypeError."""
        with tempfile.TemporaryDirectory() as tmp:
            report = build_export_report(
                {"names": {"bad_ref": [datetime.datetime(2020, 1, 1)]}})
            path = write_export_report(tmp, report)
            self.assertIn("2020-01-01",
                          Path(path).read_text(encoding="utf-8"))

    @staticmethod
    def _enospc_dump(obj, fh, **kwargs):
        """`json.dump` streams — this one streams a little, then hits ENOSPC."""
        fh.write('{\n  "merged": {\n    "titles": 3')
        raise OSError(errno.ENOSPC, "No space left on device")

    def test_a_failed_write_leaves_no_partial_report_anywhere(self):
        """release.yml uploads this file on failure; half of it is worse than none."""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(json, "dump", self._enospc_dump):
                with self.assertRaises(OSError):
                    write_export_report(tmp, build_export_report({"titles": 3}))
            meta = Path(tmp) / EXPORT_REPORT_DIRNAME
            self.assertFalse((meta / EXPORT_REPORT_FILENAME).exists())
            self.assertEqual([], sorted(p.name for p in meta.iterdir()))

    def test_an_existing_report_survives_a_failed_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(write_export_report(tmp, build_export_report({"titles": 3})))
            good = path.read_bytes()
            with mock.patch.object(json, "dump", self._enospc_dump):
                with self.assertRaises(OSError):
                    write_export_report(tmp, build_export_report({"titles": 4}))
            self.assertEqual(good, path.read_bytes())
            self.assertEqual([EXPORT_REPORT_FILENAME],
                             sorted(p.name for p in path.parent.iterdir()))


class WriteFailureGateTest(unittest.TestCase):
    """A lost file has to end the run non-zero, or the archive ships short."""

    def test_a_clean_run_has_nothing_to_fail_on(self):
        self.assertEqual({}, count_write_failures(
            merged={"counts": {"written": 3, "write_failed": 0}},
            versions={"counts": {"written": 1, "write_failed": 0}}))

    def test_every_stage_that_lost_a_file_is_named_with_its_count(self):
        self.assertEqual(
            {"merged": 2, "versions": 1},
            count_write_failures(merged={"counts": {"write_failed": 2}},
                                 versions={"counts": {"write_failed": 1}}))

    def test_a_stage_that_never_reported_counts_is_not_a_failure(self):
        self.assertEqual({}, count_write_failures(
            merged=None, versions={}, links={"counts": {}}))

    def test_a_raised_title_fails_the_run_too(self):
        """`errors` is the unswallowed half of the same loss (make_json, mkdir)."""
        self.assertEqual(
            {"merged": 2},
            count_write_failures(merged={"counts": {"written": 5, "errors": 2}},
                                 versions={"counts": {"written": 1}}))

    def test_every_declared_failing_class_is_gated(self):
        """A class declared failing but not counted here is a silent short archive.

        The loop is the point: adding a member to either tuple without teaching
        the gate about it must fail this test rather than a Thursday release.
        """
        for stage, classes in (("merged", MERGED_FAILING_CLASSES),
                               ("versions", VERSION_FAILING_CLASSES)):
            for cls in classes:
                with self.subTest(stage=stage, cls=cls):
                    self.assertEqual(
                        {stage: 1},
                        count_write_failures(**{stage: {"counts": {cls: 1}}}))

    def test_the_classes_a_stage_lost_titles_to_are_named_one_by_one(self):
        self.assertEqual(
            {"write_failed": 2, "errors": 1},
            count_failing_classes({"counts": {"written": 9, "write_failed": 2,
                                              "errors": 1, "empty": 4}}))


# --------------------------------------------------------------------------
# The gate, through the real main()
# --------------------------------------------------------------------------


class UpstreamShapedExport:
    """The half of `sefaria.export` main() touches, in upstream's own shape.

    The shape is the finding: `write_text_doc_to_disk` calls `make_json`
    *before*, and outside, the `except IOError` it wraps the write in.  So an
    unserialisable value from a partially restored dump — or an illegal path,
    or a mkdir raising anything that is not an `OSError` — raises out of the
    helper instead of being swallowed, and our loop classes it `errors`, not
    `write_failed`.
    """

    def __init__(self, export_base, broken=()):
        self.export_base = export_base
        self.broken = set(broken)
        self.written = []
        self.export_formats = (("json", self.make_json),)

    @staticmethod
    def make_json(doc):
        return json.dumps(doc, ensure_ascii=False)

    def prepare_merged_text_for_export(self, title, lang="he"):
        print(f"2 versions in {lang}")
        print(title)
        if title in self.broken:
            return {"title": title, "text": {1, 2, 3}}  # a set: dumps raises
        return {"title": title, "text": "x"}

    def prepare_text_for_export(self, doc):
        return dict(doc)

    def write_text_doc_to_disk(self, doc):
        for _fmt, fn in self.export_formats:
            out = fn(doc)                       # outside the guard, as upstream
            base = os.path.join(self.export_base, "json", doc["title"], "Hebrew")
            try:
                os.makedirs(base, exist_ok=True)
                with open(os.path.join(base, "merged.json"), "w",
                          encoding="utf-8") as fh:
                    fh.write(out)
            except IOError as e:
                sys.stderr.write(f"failed to write to disk: {e}\n")
                return
            self.written.append(doc["title"])

    @staticmethod
    def text_is_copyright(doc):
        return False

    @staticmethod
    def remove_illegal_file_chars(name):
        return name.replace("/", "")

    @staticmethod
    def export_schemas():
        print("schemas ok")

    @staticmethod
    def export_toc():
        print("toc ok")


class ExitGateEndToEndTest(SefariaStubMixin, unittest.TestCase):
    """`main()` itself: a lost title must stop the run before archiving.

    Everything after `run_exports.py` in entrypoint.sh (15_verify counts files,
    15a hashes what exists, 17 builds the archive) is happy to ship a short
    export, so the non-zero exit is the only thing standing between a raised
    title and a published release that silently dropped a book.
    """

    def _install_module(self, name, module):
        original = sys.modules.get(name)

        def restore():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original

        self.addCleanup(restore)
        sys.modules[name] = module

    def _drive_main(self, titles, broken=(), env=None, links=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        workspace = tmp.name
        os.makedirs(os.path.join(workspace, "Sefaria-Project"))
        export_base = os.path.join(workspace, "exports")

        self.install(titles=titles)             # sefaria.system.database, .model
        ex = UpstreamShapedExport(export_base, broken=broken)
        self._install_module("sefaria.export", ex)
        sys.modules["sefaria"].export = ex

        django = types.ModuleType("django")
        django.setup = lambda: None
        conf = types.ModuleType("django.conf")
        conf.settings = types.SimpleNamespace(SEFARIA_EXPORT_PATH=export_base)
        django.conf = conf
        self._install_module("django", django)
        self._install_module("django.conf", conf)

        environ = {"GITHUB_WORKSPACE": workspace}
        environ.update({k: v.replace("__EXPORTS__", export_base).replace("__WS__", workspace)
                        for k, v in (env or {}).items()})
        env = mock.patch.dict(os.environ, environ)
        env.start()
        self.addCleanup(env.stop)
        for name in (run_exports.CONTINUE_AFTER_LOSS_ENV, run_exports.PROFILE_ENV,
                     run_exports.PERF_DIR_ENV, run_exports.PROFILE_DIR_ENV, "PERF_DIR"):
            if name not in environ:
                os.environ.pop(name, None)
        self.workspace = workspace
        self.calls = []
        for stage in ("export_schemas", "export_toc"):
            original = getattr(ex, stage)
            setattr(ex, stage, (lambda f, n: lambda: (self.calls.append(n), f())[1])(
                original, stage))
        links_stub = links or (lambda: {"links": 0})
        path = mock.patch.object(sys, "path", list(sys.path))
        path.start()
        self.addCleanup(path.stop)
        self.addCleanup(os.chdir, os.getcwd())
        def run_links():
            self.calls.append("links")
            return links_stub()

        for name, stub in (("run_authors_export", lambda: None),
                           ("run_version_metadata_export", lambda: None),
                           ("run_links_export_extended", run_links)):
            patcher = mock.patch.object(run_exports, name, stub)
            patcher.start()
            self.addCleanup(patcher.stop)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = run_exports.main()
        return code, buf.getvalue(), export_base

    def test_a_title_the_run_raised_on_ends_it_non_zero(self):
        code, out, export_base = self._drive_main(
            ["Genesis", "Exodus", "BrokenBook"], broken=["BrokenBook"])
        self.assertEqual(1, code)
        self.assertNotIn("All exports completed successfully", out)
        self.assertIn("export incomplete", out)
        self.assertIn("merged lost 1 (errors=1)", out)
        self.assertIn("under names.<class>", out)
        # The report is written first, so the failing exit still names the loss…
        report = json.loads(
            (Path(export_base) / EXPORT_REPORT_DIRNAME / EXPORT_REPORT_FILENAME)
            .read_text(encoding="utf-8"))
        self.assertEqual(1, report["merged"]["counts"]["errors"])
        self.assertIn("BrokenBook", report["merged"]["names"]["errors"][0])
        # …and the book really is missing from what would have been archived.
        written = {p.parent.name for p in Path(export_base).rglob("merged.json")}
        self.assertEqual({"Genesis", "Exodus"}, written)

    def test_a_clean_run_still_exits_zero_and_says_so(self):
        code, out, _ = self._drive_main(["Genesis", "Exodus"])
        self.assertEqual(0, code)
        self.assertIn("All exports completed successfully", out)
        self.assertNotIn("export incomplete", out)

    def test_the_texts_are_final_before_the_links_export_starts(self):
        """The archive is started then, on the cores the links export leaves idle."""
        seen = []

        def links():
            json_dir = Path(self.workspace) / "exports" / "json"
            seen.append(((Path(self.workspace) / "texts.final").exists(),
                         sorted(str(p.relative_to(json_dir)) for p in json_dir.rglob("*.json"))))
            return {"links": 0}

        code, _, _ = self._drive_main(["Genesis"], links=links,
                                      env={"TEXTS_FINAL": "__WS__/texts.final"})
        self.assertEqual(0, code)
        self.assertEqual([(True, [os.path.join("Genesis", "merged.json")])], seen)

    def test_a_lost_title_never_starts_the_archive(self):
        for extra in ({}, {run_exports.CONTINUE_AFTER_LOSS_ENV: "1"}):
            with self.subTest(extra=extra):
                code, _, _ = self._drive_main(
                    ["Genesis", "BrokenBook"], broken=["BrokenBook"],
                    env={"TEXTS_FINAL": "__WS__/texts.final", **extra})
                self.assertEqual(1, code)
                self.assertFalse((Path(self.workspace) / "texts.final").exists())

    # ---- E21: stop before the heavy stages once a title is known lost ----

    def _report(self, export_base):
        return json.loads((Path(export_base) / EXPORT_REPORT_DIRNAME / EXPORT_REPORT_FILENAME)
                          .read_text(encoding="utf-8"))

    def test_a_lost_title_stops_the_run_before_links_schemas_and_toc(self):
        code, out, export_base = self._drive_main(
            ["Genesis", "BrokenBook"], broken=["BrokenBook"])
        self.assertEqual(1, code)
        self.assertEqual([], self.calls)
        self.assertNotIn("Running export_links", out)
        self.assertNotIn("Running export_schemas", out)
        self.assertIn("not running links, schemas, toc", out)
        self.assertIn(run_exports.CONTINUE_AFTER_LOSS_ENV, out)
        # The same named lost-title output as before…
        self.assertIn("merged lost 1 (errors=1)", out)
        self.assertIn("under names.<class>", out)
        self.assertNotIn("All exports completed successfully", out)
        # …and a complete report that says outright what did not run.
        report = self._report(export_base)
        self.assertEqual(["links", "schemas", "toc"], report["stages_not_run"])
        self.assertNotIn("links", report)
        self.assertNotIn("stage_failed", report)
        self.assertEqual(1, report["merged"]["counts"]["errors"])
        self.assertIn("BrokenBook", report["merged"]["names"]["errors"][0])
        self.assertIn("versions", report)

    def test_the_diagnostic_mode_runs_every_stage_and_still_fails(self):
        code, out, export_base = self._drive_main(
            ["Genesis", "BrokenBook"], broken=["BrokenBook"],
            env={run_exports.CONTINUE_AFTER_LOSS_ENV: "1"})
        self.assertEqual(1, code)
        self.assertEqual(["links", "export_schemas", "export_toc"], self.calls)
        self.assertIn("merged lost 1 (errors=1)", out)
        self.assertNotIn("All exports completed successfully", out)
        report = self._report(export_base)
        self.assertNotIn("stages_not_run", report)
        self.assertEqual({"links": 0}, report["links"])

    def test_a_successful_report_gains_no_key(self):
        code, _, export_base = self._drive_main(["Genesis", "Exodus"])
        self.assertEqual(0, code)
        self.assertEqual(["links", "export_schemas", "export_toc"], self.calls)
        report_file = Path(export_base) / EXPORT_REPORT_DIRNAME / EXPORT_REPORT_FILENAME
        report = json.loads(report_file.read_text(encoding="utf-8"))
        self.assertEqual({"schema_version", "merged", "versions", "links"}, set(report))
        # Byte-for-byte what the 1e8c730 builder writes for the same sections.
        import test_links_export_equivalence as eq
        oracle = eq.load_oracle()
        with tempfile.TemporaryDirectory() as tmp:
            path = oracle.write_export_report(tmp, oracle.build_export_report(
                report["merged"], report["versions"], report["links"]))
            self.assertEqual(Path(path).read_bytes(), report_file.read_bytes())

    def test_a_stage_that_raises_still_leaves_a_report_naming_it(self):
        def boom():
            raise RuntimeError("cursor died")

        code, out, export_base = self._drive_main(["Genesis"], links=boom)
        self.assertEqual(1, code)
        self.assertIn("export step failed: cursor died", out)
        report = self._report(export_base)
        self.assertEqual("links", report["stage_failed"])
        self.assertEqual(["schemas", "toc"], report["stages_not_run"])
        self.assertNotIn("links", report)
        self.assertEqual(1, report["merged"]["counts"]["written"])

    def test_stage_timings_are_written_outside_the_export_tree(self):
        code, out, export_base = self._drive_main(["Genesis"])
        self.assertEqual(0, code)
        perf = Path(self.workspace) / "output" / "performance" / run_exports.PERF_FILENAME
        data = json.loads(perf.read_text(encoding="utf-8"))
        self.assertEqual({"authors", "version_metadata", "merged", "versions", "links",
                          "schemas", "toc"},
                         set(data["stages"]))
        self.assertTrue(all(s["status"] == "ok" for s in data["stages"].values()))
        self.assertIn("⏱️  stage links: wall", out)
        self.assertFalse(any("performance" in str(p) or "pstats" in str(p)
                             for p in Path(export_base).rglob("*")))

    def test_a_requested_profile_lands_beside_the_timings(self):
        code, out, export_base = self._drive_main(
            ["Genesis"], env={run_exports.PROFILE_ENV: "links,merged"})
        self.assertEqual(0, code)
        profile_dir = Path(self.workspace) / "output" / "profile"
        self.assertTrue((profile_dir / "links.pstats").is_file())
        self.assertTrue((profile_dir / "merged.pstats").is_file())
        text = (profile_dir / f"links-top{run_exports.PROFILE_TOP_N}.txt").read_text(
            encoding="utf-8")
        self.assertIn("by cumulative", text)
        self.assertFalse((profile_dir / "versions.pstats").exists())

    def test_stage_boundaries_reach_the_pipeline_wide_accounting(self):
        import importlib.util
        if importlib.util.find_spec("perf_report") is None:
            self.skipTest("perf_report.py is not part of this checkout")
        code, _, _ = self._drive_main(["Genesis"], env={"PERF_DIR": "__WS__/output/performance"})
        self.assertEqual(0, code)
        marks = [json.loads(line) for line in
                 (Path(self.workspace) / "output" / "performance" / "marks.jsonl")
                 .read_text(encoding="utf-8").splitlines()]
        self.assertEqual(
            [(e, s) for s in ("authors", "version_metadata", "merged", "versions", "links",
                              "schemas", "toc")
             for e in ("begin", "end")],
            [(m["event"], m["stage"]) for m in marks])
        self.assertTrue((Path(self.workspace) / "output" / "performance"
                         / run_exports.PERF_FILENAME).is_file())

    def test_measurements_are_refused_inside_the_export_tree(self):
        code, out, export_base = self._drive_main(
            ["Genesis"], env={run_exports.PERF_DIR_ENV: "__EXPORTS__/metadata/perf"})
        self.assertEqual(0, code)
        self.assertIn("refusing to write measurements under the exports tree", out)
        self.assertFalse((Path(export_base) / "metadata" / "perf").exists())

    def test_an_unknown_profile_stage_fails_before_any_work(self):
        with self.assertRaisesRegex(RuntimeError, "unknown stage"):
            self._drive_main(["Genesis"], env={run_exports.PROFILE_ENV: "linkz"})
        self.assertEqual([], self.calls)


if __name__ == "__main__":
    unittest.main()

"""The links export, pinned byte-for-byte to the implementation it replaced.

`run_links_export_extended` was rewritten for speed (issue #8: E05 cursor
projection, E06 the 5.2M-row loop). The rule is that not one output byte or
counter changes, so these tests run the *original* function — frozen verbatim
in testdata/run_exports_at_1e8c730.py, checked against its git blob id — and
the current one over the same fake `links` collection, and require identical
links{N}.csv chunks, aggregate files, link-visibility sidecar, returned stats
and (timings aside) log lines.

The fake collection is built to reach every branch: malformed refs,
unparsable refs on either or both sides, legacy rewrites (one side, both
sides, a rewrite that still fails, a rewrite that already exists in the new
form), charLevelData valid / malformed / explicit null, every suppression bit,
a depth that is missing or raises, the commentary/targum split, ties in the
aggregate counts, CSV-hostile text, and chunk boundaries that fall on skipped
documents. Every tuning knob (ref cache, prefetch thread, batch size) must
leave all of it unchanged.

Like the other exporter tests these need neither Sefaria nor Mongo.
"""
import contextlib
import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import links_query
import run_exports

HERE = Path(__file__).resolve().parent
ORACLE_PATH = HERE / "testdata" / "run_exports_at_1e8c730.py"
# `git rev-parse 1e8c730:run_exports.py` — the blob the oracle must still be.
ORACLE_BLOB = "54332b1a5ad0669374c5d36f92e1055e5900ef5b"
ORACLE_CHUNK_LINE = "    new_links_file_size = 300000\n"

try:
    import unicodecsv as real_unicodecsv
except ImportError:  # CI installs only a few packages; see CsvEncoderEquivalenceTest
    real_unicodecsv = None


def git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def unicodecsv_shim():
    """unicodecsv's Python 3 writer path: csv.writer(excel) + per-write UTF-8."""
    mod = types.ModuleType("unicodecsv")

    class Writer:
        def __init__(self, f, dialect=csv.excel, encoding="utf-8", errors="strict"):
            class Wrap:
                def write(self, s):
                    return f.write(s.encode(encoding, errors))

            self._writer = csv.writer(Wrap(), dialect)

        def writerow(self, row):
            return self._writer.writerow(row)

    mod.writer = Writer
    return mod


def load_oracle(chunk_size=None):
    """The 1e8c730 module, optionally with its hard-coded chunk size lowered."""
    source = ORACLE_PATH.read_text(encoding="utf-8")
    if chunk_size is not None:
        assert source.count(ORACLE_CHUNK_LINE) == 1
        source = source.replace(
            ORACLE_CHUNK_LINE, f"    new_links_file_size = {chunk_size}\n")
    module = types.ModuleType("run_exports_oracle_1e8c730")
    module.__file__ = str(ORACLE_PATH)
    exec(compile(source, str(ORACLE_PATH), "exec"), module.__dict__)
    return module


# --------------------------------------------------------------------------
# A fake Sefaria
# --------------------------------------------------------------------------


class StubInputError(Exception):
    pass


class StubIndex:
    def __init__(self, title, categories):
        self.title = title
        self.categories = categories


class StubNode:
    def __init__(self, depth):
        if depth is not None:
            self.depth = depth


class RaisingDepthNode:
    @property
    def depth(self):
        raise RuntimeError("no depth here")


# tref -> (index title, book, categories, depth (None = node without one,
# "raise" = node whose depth raises, "none-node" = index_node None), sections)
VALID = {
    "Genesis 1:1": ("Genesis", "Genesis", ["Tanakh", "Torah"], 2, [1, 1]),
    "Genesis 1": ("Genesis", "Genesis", ["Tanakh", "Torah"], 2, [1]),
    "Genesis 2:3": ("Genesis", "Genesis", ["Tanakh", "Torah"], 2, [2, 3]),
    "Genesis 1:1-2:3": ("Genesis", "Genesis", ["Tanakh", "Torah"], 2, [1, 1]),
    "Exodus 3:4": ("Exodus", "Exodus", ["Tanakh", "Torah"], 2, [3, 4]),
    " Exodus 3:4 ": ("Exodus", "Exodus", ["Tanakh", "Torah"], 2, [3, 4]),  # kept verbatim
    "Rashi on Genesis 1:1:1": ("Rashi on Genesis", "Rashi on Genesis",
                               ["Tanakh", "Commentary"], 3, [1, 1, 1]),
    "Rashi on Genesis 1:1": ("Rashi on Genesis", "Rashi on Genesis",
                             ["Tanakh", "Commentary"], 3, [1, 1]),
    "Rashi on Genesis 1": ("Rashi on Genesis", "Rashi on Genesis",
                           ["Tanakh", "Commentary"], 3, [1]),
    "Berakhot 2a": ("Berakhot", "Berakhot", ["Talmud", "Bavli"], 2, [3]),
    "Berakhot 2a:1": ("Berakhot", "Berakhot", ["Talmud", "Bavli"], 2, [3, 1]),
    "Berakhot 2a-9b": ("Berakhot", "Berakhot", ["Talmud", "Bavli"], 2, [3]),
    "Pesachim 36a": ("Pesachim", "Pesachim", ["Talmud", "Bavli"], 2, [71]),
    "Vayikra Rabbah 9:3": ("Vayikra Rabbah", "Vayikra Rabbah", ["Midrash"], 2, [9, 3]),
    "Tanna DeBei Eliyahu Zuta 4:1": ("Tanna DeBei Eliyahu Zuta", "Tanna DeBei Eliyahu Zuta",
                                     ["Midrash"], 2, [4, 1]),
    "Tanna DeBei Eliyahu Zuta 1:1": ("Tanna DeBei Eliyahu Zuta", "Tanna DeBei Eliyahu Zuta",
                                     ["Midrash"], 2, [1, 1]),
    # CSV-hostile titles: comma, quote, Hebrew, newline.
    'Sefer "Quoted", Part 1:2': ('Sefer "Quoted", Part', 'Sefer "Quoted", Part',
                                 ["Halakhah, Misc"], 2, [1, 2]),
    "ספר עברי 1:1": ("ספר עברי", "ספר עברי, חלק", ["קבלה"], 2, [1, 1]),
    "Odd\nTitle 1:1": ("Odd\nTitle", "Odd\r\nTitle", ["Reference"], 2, [1, 1]),
    # Depth edge cases.
    "NoDepth 1": ("NoDepth", "NoDepth", ["Liturgy"], None, [1]),
    "RaisingDepth 1": ("RaisingDepth", "RaisingDepth", ["Liturgy"], "raise", [1]),
    "NoNode 1": ("NoNode", "NoNode", ["Liturgy"], "none-node", [1]),
}

PEREK = {"Berakhot 2a-9b"}
PARASHA = {"Genesis 1:1-2:3"}


class StubRef:
    calls = 0

    def __init__(self, tref):
        type(self).calls += 1
        if not isinstance(tref, str) or tref not in VALID:
            raise StubInputError(tref)
        title, book, categories, depth, sections = VALID[tref]
        self.index = StubIndex(title, categories)
        self.book = book
        self.sections = list(sections)
        if depth == "raise":
            self.index_node = RaisingDepthNode()
        elif depth == "none-node":
            self.index_node = None
        else:
            self.index_node = StubNode(depth)


ZUTA_OLD = "Tanna DeBei Eliyahu Zuta, Seder Eliyahu Zuta 4:1"
ZUTA_OLD_1 = "Tanna DeBei Eliyahu Zuta, Seder Eliyahu Zuta 1:1"
ZUTA_OLD_BAD = "Tanna DeBei Eliyahu Zuta, Seder Eliyahu Zuta 99:1"  # rewrite fails too

CLD_OK = [
    {"startChar": 0, "endChar": 12, "versionTitle": 'Vilna, "Ed." 1880', "language": "he"},
    {"startWord": 2, "endWord": 5, "versionTitle": "מהדורה, א", "language": "he"},
]


def link_docs():
    """Every branch of the loop, in the order the cursor yields them."""
    extra = {"auto": True, "generated_by": "x", "expandedRefs0": ["a"], "availableLangs": [["he"]],
             "highlightedWords": ["w"], "source_text_oid": 7}
    docs = [
        {"refs": ["Genesis 1:1", "Rashi on Genesis 1:1:1"], "type": "commentary", **extra},
        {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": "quotation"},
        {"refs": ["Genesis 1:1", "Berakhot 2a:1"]},                              # no type
        {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": None},
        {"refs": ["Genesis 1:1", "Rashi on Genesis 1:1:1"], "type": "Commentary"},
        {"refs": ["Genesis 1:1", "Rashi on Genesis 1:1:1"], "type": "targum"},
        {"refs": ["Genesis 1:1", "Rashi on Genesis 1:1:1"], "type": "Targum"},
        {"refs": ["Genesis 1:1", "Rashi on Genesis 1:1:1"], "type": 5},          # raw BSON int
        {"refs": ["Genesis 1", "Exodus 3:4"], "type": ""},                       # anchor not segment
        {"refs": ["Genesis 1:1", "Rashi on Genesis 1"], "type": ""},             # other too coarse
        {"refs": ["Genesis 1:1", "Rashi on Genesis 1:1"], "type": ""},           # other one short: ok
        {"refs": ["Berakhot 2a-9b", "Genesis 1:1"], "type": "reference"},        # whole perek
        {"refs": ["Genesis 1:1-2:3", "Berakhot 2a-9b"], "type": "reference"},    # parasha + perek
        {"refs": ["NoDepth 1", "Genesis 1:1"], "type": ""},
        {"refs": ["RaisingDepth 1", "NoNode 1"], "type": ""},
        # charLevelData: valid, malformed shapes, explicit null.
        {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": "quotation", "charLevelData": CLD_OK},
        {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": "", "charLevelData": [CLD_OK[0]]},
        {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": "", "charLevelData": {"a": 1}},
        {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": "", "charLevelData": "bad"},
        {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": "", "charLevelData": None},
        {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": "",
         "charLevelData": [{"x": 'q"uote\n'}, None]},
        # Malformed refs.
        {"type": "commentary"},
        {"refs": "Genesis 1:1", "type": ""},
        {"refs": ["Genesis 1:1"], "type": ""},
        {"refs": None},
        {"refs": [], "type": ""},
        # More than two refs: only the first two count.
        {"refs": ["Exodus 3:4", "Genesis 1:1", "Berakhot 2a"], "type": "x"},
        # Unparsable: either side, both, non-string.
        {"refs": ["A Dictionary of the Talmud, אַלּוֹאין 1", "Genesis 1:1"], "type": ""},
        {"refs": ["Genesis 1:1", "Shulchan Aruch HaRav 1:1:3"], "type": ""},
        {"refs": ["Sheet 12", "Sheet 13"], "type": ""},
        {"refs": [17, "Genesis 1:1"], "type": ""},
        {"refs": ["Genesis 1:1", None], "type": ""},
        # Legacy rewrites.
        {"refs": ["Vayikra Rabbah 9:3", ZUTA_OLD], "type": "mesorat hashas"},
        {"refs": ["Genesis 1:1", "Tanna DeBei Eliyahu Zuta 1:1"], "type": ""},
        {"refs": [ZUTA_OLD_1, "Genesis 1:1"], "type": "mesorat hashas"},       # duplicate
        {"refs": [ZUTA_OLD_1, ZUTA_OLD], "type": "mesorat hashas"},             # both sides
        {"refs": [ZUTA_OLD_BAD, "Genesis 1:1"], "type": "mesorat hashas"},      # still bad
        # CSV-hostile values.
        {"refs": ['Sefer "Quoted", Part 1:2', "ספר עברי 1:1"], "type": 'with "quote", comma'},
        {"refs": ["Odd\nTitle 1:1", "Genesis 1:1"], "type": "line\nbreak\r\nand cr\r"},
        {"refs": ["ספר עברי 1:1", "Odd\nTitle 1:1"], "type": " padded "},
        {"refs": [" Exodus 3:4 ", "Genesis 1:1"], "type": "quotation"},
    ]
    # Ties in the aggregates: equal counts in different first-seen order.
    for _ in range(3):
        docs.append({"refs": ["Pesachim 36a", "Vayikra Rabbah 9:3"], "type": "reference"})
        docs.append({"refs": ["Exodus 3:4", "Berakhot 2a:1"], "type": "reference"})
        docs.append({"refs": ["Genesis 2:3", "Pesachim 36a"], "type": "commentary"})
    for n, doc in enumerate(docs):
        doc["_id"] = f"oid{n:04d}"
    return docs


def chunk_boundary_docs(chunk):
    """Skipped documents on and around every chunk boundary, ending on one."""
    docs = []
    good = {"refs": ["Genesis 1:1", "Exodus 3:4"], "type": "quotation"}
    for n in range(chunk * 3 + 1):
        if n % chunk in (0, chunk - 1) or n == chunk * 3:
            doc = {"refs": ["Sheet 1", "Genesis 1:1"], "type": ""} if n % 2 else {"type": "x"}
        else:
            doc = dict(good)
        doc["_id"] = f"b{n}"
        docs.append(doc)
    return docs


class FakeLinks:
    """The `links` collection: yields docs in cursor order, projects like mongod."""

    def __init__(self, docs):
        self._docs = docs
        self.finds = []

    def estimated_document_count(self):
        return len(self._docs)

    def _project(self, projection):
        if not projection:
            return [dict(d) for d in self._docs]
        keep = {k for k, v in projection.items() if v}
        if projection.get("_id", 1):
            keep.add("_id")
        return [{k: v for k, v in d.items() if k in keep} for d in self._docs]

    def find(self, filter=None, projection=None, sort=None):
        self.finds.append({"filter": filter, "projection": projection, "sort": sort})
        docs = self._project(projection)
        finds = self.finds

        class Cursor:
            def sort(self, spec):            # the 1e8c730 call shape
                finds[-1]["sort"] = spec
                return self

            def batch_size(self, n):
                finds[-1]["batch_size"] = n
                return self

            def __iter__(self):
                return iter(docs)

            def close(self):
                pass

        return Cursor()

    def find_one(self, query, projection=None):
        wanted = query["refs"]["$all"]
        for d in self._docs:
            refs = d.get("refs")
            if isinstance(refs, list) and all(r in refs for r in wanted):
                return {"_id": d["_id"]}
        return None


def install_fake_sefaria(test, docs):
    database = types.ModuleType("sefaria.system.database")
    database.db = types.SimpleNamespace(links=FakeLinks(docs))
    exceptions = types.ModuleType("sefaria.system.exceptions")
    exceptions.InputError = StubInputError
    text_mod = types.ModuleType("sefaria.model.text")
    text_mod.Ref = StubRef
    helper_text = types.ModuleType("sefaria.helper.text")
    helper_text.get_parasha_ref_set = lambda: set(PARASHA)
    helper_text.get_talmud_perek_ref_set = lambda: set(PEREK)
    modules = {
        "sefaria": types.ModuleType("sefaria"),
        "sefaria.system": types.ModuleType("sefaria.system"),
        "sefaria.system.database": database,
        "sefaria.system.exceptions": exceptions,
        "sefaria.model": types.ModuleType("sefaria.model"),
        "sefaria.model.text": text_mod,
        "sefaria.helper": types.ModuleType("sefaria.helper"),
        "sefaria.helper.text": helper_text,
    }
    if real_unicodecsv is None:
        modules["unicodecsv"] = unicodecsv_shim()
    for name, mod in modules.items():
        test.addCleanup(_restorer(name, sys.modules.get(name)))
        sys.modules[name] = mod
    return database.db.links


def _restorer(name, original):
    def restore():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original
    return restore


# Lines whose content is a duration, or that only the new code prints.
_TIMING_LINE = re.compile(
    r"^\s*(slowest categories:|⏱️|cursor: |ref cache: )")
_ELAPSED = re.compile(r" elapsed \S+( eta ~\S+)?$")


def comparable_log(text):
    out = []
    for line in text.splitlines():
        if _TIMING_LINE.search(line):
            continue
        line = re.sub(r"links export done in \S+:", "links export done in <t>:", line)
        out.append(_ELAPSED.sub("", line))
    return out


def tree_bytes(root):
    root = Path(root)
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


class OracleTest(unittest.TestCase):
    def test_the_oracle_is_the_1e8c730_function_untouched(self):
        self.assertEqual(ORACLE_BLOB, git_blob_id(ORACLE_PATH.read_bytes()))

    def test_the_production_chunk_size_is_the_oracles(self):
        self.assertEqual(1, ORACLE_PATH.read_text(encoding="utf-8").count(ORACLE_CHUNK_LINE))
        self.assertEqual(300000, run_exports.LINKS_DOCS_PER_FILE)


class LinksExportEquivalenceTest(unittest.TestCase):
    """New vs 1e8c730 over the same fake collection: every byte, every counter."""

    def run_export(self, impl, docs, env=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        links = install_fake_sefaria(self, docs)
        environ = {"SEFARIA_EXPORT_PATH": tmp.name}
        environ.update(env or {})
        with mock.patch.dict(os.environ, environ), \
                mock.patch.object(impl, "_sefaria_project_sha", return_value="a" * 40):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                stats = impl.run_links_export_extended()
        return {"stats": stats, "files": tree_bytes(tmp.name),
                "log": comparable_log(buf.getvalue()), "finds": links.finds}

    def assert_same_export(self, docs, chunk=None, env=None):
        oracle = load_oracle(chunk)
        expected = self.run_export(oracle, docs)
        patch = (mock.patch.object(run_exports, "LINKS_DOCS_PER_FILE", chunk)
                 if chunk else contextlib.nullcontext())
        with patch:
            actual = self.run_export(run_exports, docs, env)
        self.assertEqual(sorted(expected["files"]), sorted(actual["files"]))
        for name, data in expected["files"].items():
            self.assertEqual(data, actual["files"][name], f"{name} differs")
        self.assertEqual(expected["stats"], actual["stats"])
        self.assertEqual(json.dumps(expected["stats"], ensure_ascii=False, sort_keys=True),
                         json.dumps(actual["stats"], ensure_ascii=False, sort_keys=True))
        self.assertEqual(expected["log"], actual["log"])
        return expected, actual

    KNOBS = (
        {},                                      # the defaults: cache + prefetch on
        {"SEFARIA_LINKS_REF_CACHE": "0", "SEFARIA_LINKS_PREFETCH_DOCS": "0"},
        {"SEFARIA_LINKS_REF_CACHE": "1000"},
        {"SEFARIA_LINKS_REF_CACHE": "3"},        # cleared over and over
        {"SEFARIA_LINKS_PREFETCH_DOCS": "2000"},
        {"SEFARIA_LINKS_BATCH_SIZE": "5"},
        {"SEFARIA_LINKS_REF_CACHE": "7", "SEFARIA_LINKS_PREFETCH_DOCS": "1",
         "SEFARIA_LINKS_BATCH_SIZE": "1000"},
    )

    def test_a_non_idempotent_upstream_ref_is_called_exactly_as_before(self):
        """Upstream Ref() can raise on its FIRST call for a tref and succeed on
        the next (export benchmark run 47211307620: "Nefesh David on Zohar
        1:238a").  The release drops such a row as unparsable; any extra Ref()
        call - a retry, a "fast path" that re-parses - writes it instead.  The
        call sequence per side must stay exactly one Ref() per tref, in order,
        whatever the knobs."""
        flaky = {"Exodus 3:4", "Rashi on Genesis 1:1:1"}

        class FlakyRef(StubRef):
            seen = set()

            def __init__(self, tref):
                if tref in flaky and tref not in FlakyRef.seen:
                    FlakyRef.seen.add(tref)
                    type(self).calls += 1
                    raise StubInputError(tref)
                super().__init__(tref)

        for env in self.KNOBS:
            with self.subTest(env=env):
                FlakyRef.seen = set()
                with mock.patch(__name__ + ".StubRef", FlakyRef):
                    oracle_docs = link_docs()
                    expected = self.run_export(load_oracle(), oracle_docs)
                FlakyRef.seen = set()
                with mock.patch(__name__ + ".StubRef", FlakyRef):
                    actual = self.run_export(run_exports, link_docs(), env)
                self.assertGreater(expected["stats"]["counts"]["refs_unparsable"],
                                   self.run_export(load_oracle(), link_docs())["stats"]["counts"]["refs_unparsable"],
                                   "the flaky refs must really drop rows in the oracle")
                self.assertEqual(expected["files"], actual["files"])
                self.assertEqual(expected["stats"], actual["stats"])

    def test_every_branch_is_byte_identical(self):
        for env in self.KNOBS:
            with self.subTest(env=env):
                expected, actual = self.assert_same_export(link_docs(), env=env)
                # The dataset really reaches the branches it claims to.
                c = expected["stats"]["counts"]
                self.assertTrue(all(c[k] for k in (
                    "written", "refs_unparsable", "refs_malformed", "legacy_duplicate",
                    "charLevelData", "charLevelData_malformed")), c)
                rewrites = expected["stats"]["legacy_ref_rewrites"]
                self.assertEqual((3, 1, 4), (rewrites["links"], rewrites["skipped_existing"],
                                             rewrites["sides"]))
                self.assertTrue(all(expected["stats"]["unparsable_by_title"].values()))

    def test_chunk_boundaries_on_skipped_documents_are_byte_identical(self):
        for chunk in (1, 2, 7):
            for env in self.KNOBS[:4]:
                with self.subTest(chunk=chunk, env=env):
                    expected, _ = self.assert_same_export(
                        chunk_boundary_docs(chunk) + link_docs(), chunk=chunk, env=env)
                    self.assertGreater(len([n for n in expected["files"]
                                            if re.match(r"links/links\d+\.csv$", n)]), 3)

    def test_a_chunk_opened_by_a_skipped_last_document_is_header_only(self):
        docs = chunk_boundary_docs(3)
        expected, _ = self.assert_same_export(docs, chunk=3)
        last = max((n for n in expected["files"] if re.match(r"links/links\d+\.csv$", n)),
                   key=lambda n: int(re.search(r"\d+", n).group()))
        self.assertEqual(1, expected["files"][last].count(b"\r\n"))

    def test_an_empty_collection_is_identical(self):
        self.assert_same_export([])

    def test_the_cursor_is_the_shared_projected_index_backed_query(self):
        _, actual = self.assert_same_export(link_docs(), env={"SEFARIA_LINKS_BATCH_SIZE": "500"})
        find = actual["finds"][0]
        self.assertEqual(links_query.LINKS_EXPORT_FILTER, find["filter"])
        self.assertEqual(links_query.LINKS_EXPORT_PROJECTION, find["projection"])
        self.assertEqual(links_query.LINKS_EXPORT_SORT, find["sort"])
        self.assertEqual(500, find["batch_size"])

    def test_without_a_batch_size_the_driver_default_is_kept(self):
        _, actual = self.assert_same_export(link_docs())
        self.assertNotIn("batch_size", actual["finds"][0])

    def test_a_bad_knob_fails_before_any_row(self):
        for env in ({"SEFARIA_LINKS_BATCH_SIZE": "lots"},
                    {"SEFARIA_LINKS_BATCH_SIZE": "-1"},
                    {"SEFARIA_LINKS_PREFETCH_DOCS": "3000000"},
                    {"SEFARIA_LINKS_REF_CACHE": "1e6"}):
            with self.subTest(env=env):
                with self.assertRaises(RuntimeError):
                    self.run_export(run_exports, link_docs(), env)


class ProjectionSemanticsTest(unittest.TestCase):
    """A projected document reaches the loop exactly as the full one did."""

    def test_the_projection_names_every_field_the_loop_reads(self):
        source = Path(run_exports.__file__).read_text(encoding="utf-8")
        body = source[source.index("def run_links_export_extended"):
                      source.index("AUTHORS_EXPORT_FILENAME =")]
        read = set(re.findall(r"""link(?:\.get\(|\[)['"](\w+)['"]""", body))
        self.assertEqual({"_id", "refs", "type", "charLevelData"}, read)
        self.assertEqual(read, set(links_query.LINKS_EXPORT_PROJECTION))
        self.assertTrue(all(v == 1 for v in links_query.LINKS_EXPORT_PROJECTION.values()))

    def test_the_oracle_reads_no_other_field(self):
        source = ORACLE_PATH.read_text(encoding="utf-8")
        body = source[source.index("def run_links_export_extended"):
                      source.index("AUTHORS_EXPORT_FILENAME =")]
        read = set(re.findall(r"""link(?:\.get\(|\[)['"](\w+)['"]""", body))
        self.assertEqual(set(links_query.LINKS_EXPORT_PROJECTION), read)

    def test_explain_command_explains_the_export_cursor(self):
        cmd = links_query.explain_command(1234)
        self.assertEqual({
            "explain": {
                "find": "links",
                "filter": {},
                "projection": {"_id": 1, "refs": 1, "type": 1, "charLevelData": 1},
                "sort": {"refs.0": 1},
            },
            "verbosity": "queryPlanner",
            "maxTimeMS": 1234,
        }, cmd)
        self.assertEqual(10000, links_query.explain_command()["maxTimeMS"])
        # A fresh dict each time: a caller mutating it cannot change the export.
        cmd["explain"]["filter"]["x"] = 1
        self.assertEqual({}, links_query.LINKS_EXPORT_FILTER)


@unittest.skipIf(real_unicodecsv is None,
                 "unicodecsv is not installed (Sefaria requirements pin 0.14.1)")
class CsvEncoderEquivalenceTest(unittest.TestCase):
    """stdlib csv over a UTF-8 text file == unicodecsv over a binary file."""

    ROWS = [
        ["Citation 1", "Citation 2", "Conection Type"],
        ["בראשית א:א", 'quote "x"', "a,b", "line\nbreak", "cr\rx", "crlf\r\ny", "", None,
         0, -5, 3.5, 2 ** 70, True,
         json.dumps({"a": 'q"uote', "b": "ש", "n": None}, ensure_ascii=False, sort_keys=True),
         " lead", "trail ", "\t", "'", "\x00x", "‏אְ", "😀", "﻿bom",
         "a;b|c", "\\", "\"", '""', " sep"],
        [],
        [""],
        ("tuple", "row"),
    ]

    def write_both(self, rows):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = os.path.join(tmp, "a.csv"), os.path.join(tmp, "b.csv")
            errors = []
            with open(a, "wb") as fh:
                w = real_unicodecsv.writer(fh)
                for row in rows:
                    try:
                        w.writerow(row)
                    except Exception as exc:
                        errors.append(("unicodecsv", type(exc)))
            with open(b, "w", encoding="utf-8", newline="", buffering=1 << 20) as fh:
                w = csv.writer(fh)
                for row in rows:
                    try:
                        w.writerow(row)
                    except Exception as exc:
                        errors.append(("csv", type(exc)))
            return Path(a).read_bytes(), Path(b).read_bytes(), errors

    def test_every_value_shape_writes_the_same_bytes(self):
        a, b, errors = self.write_both(self.ROWS)
        self.assertEqual([], errors)
        self.assertEqual(a, b)
        self.assertTrue(a.endswith(b"\r\n"))
        self.assertIn("בראשית".encode("utf-8"), a)

    def test_an_unencodable_string_fails_both_the_same_way(self):
        # Impossible from Mongo (BSON strings are valid UTF-8, decoded
        # strictly), but if it ever happened neither writer may swallow it.
        a, b, errors = self.write_both([["ok"], ["lone \udc80 surrogate"], ["after"]])
        self.assertEqual([("unicodecsv", UnicodeEncodeError), ("csv", UnicodeEncodeError)],
                         errors)
        self.assertEqual(a, b)

    def test_the_test_shim_is_the_real_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = os.path.join(tmp, "a"), os.path.join(tmp, "b")
            with open(a, "wb") as fh:
                w = real_unicodecsv.writer(fh)
                for row in self.ROWS:
                    w.writerow(row)
            with open(b, "wb") as fh:
                w = unicodecsv_shim().writer(fh)
                for row in self.ROWS:
                    w.writerow(row)
            self.assertEqual(Path(a).read_bytes(), Path(b).read_bytes())


class CachedRefParserTest(unittest.TestCase):
    def setUp(self):
        StubRef.calls = 0

    def test_off_is_the_ref_class_itself(self):
        self.assertIs(StubRef, run_exports.cached_ref_parser(StubRef, 0))

    def test_a_view_carries_what_the_loop_reads_and_nothing_else(self):
        parse = run_exports.cached_ref_parser(StubRef, 10)
        view, ref = parse("Genesis 1:1"), StubRef("Genesis 1:1")
        self.assertEqual(ref.book, view.book)
        self.assertEqual(ref.sections, view.sections)
        self.assertEqual(vars(ref.index), vars(view.index))
        self.assertEqual(ref.index_node.depth, view.index_node.depth)
        with self.assertRaises(AttributeError):
            view.normal  # noqa: B018 - a Ref attribute the loop never reads

    def test_repeats_are_served_from_the_cache(self):
        parse = run_exports.cached_ref_parser(StubRef, 10)
        first = parse("Genesis 1:1")
        self.assertIs(first, parse("Genesis 1:1"))
        self.assertEqual(1, StubRef.calls)

    def test_failures_are_never_cached(self):
        parse = run_exports.cached_ref_parser(StubRef, 10)
        for _ in range(3):
            with self.assertRaises(StubInputError):
                parse("Sheet 1")
        self.assertEqual(3, StubRef.calls)
        self.assertEqual({}, parse.cache)

    def test_non_strings_and_empty_strings_bypass_the_cache(self):
        parse = run_exports.cached_ref_parser(StubRef, 10)
        for bad in (None, 17, "", b"Genesis 1:1"):
            with self.assertRaises(StubInputError):
                parse(bad)
        self.assertEqual({}, parse.cache)

    def test_the_cache_is_bounded(self):
        parse = run_exports.cached_ref_parser(StubRef, 3)
        for tref in list(VALID)[:10]:
            parse(tref)
            self.assertLessEqual(len(parse.cache), 3)


class IterPrefetchedTest(unittest.TestCase):
    def test_order_is_preserved_across_handoff_chunks(self):
        items = list(range(5000))
        for ahead in (0, 1, 1024, 1025, 3000, 100000):
            with self.subTest(ahead=ahead):
                self.assertEqual(items, list(run_exports.iter_prefetched(iter(items), ahead)))

    def test_a_cursor_error_surfaces_after_the_documents_before_it(self):
        def cursor():
            yield from range(2500)
            raise ValueError("getMore failed")

        got = []
        with self.assertRaisesRegex(ValueError, "getMore failed"):
            for item in run_exports.iter_prefetched(cursor(), 2048):
                got.append(item)
        self.assertEqual(list(range(2500)), got)

    def test_abandoning_the_iteration_stops_the_thread(self):
        import threading

        def endless():
            n = 0
            while True:
                yield n
                n += 1

        rows = run_exports.iter_prefetched(endless(), 2048)
        self.assertEqual(0, next(rows))
        rows.close()
        self.assertFalse(any(t.name == "links-prefetch" and t.is_alive()
                             for t in threading.enumerate()))


if __name__ == "__main__":
    unittest.main()

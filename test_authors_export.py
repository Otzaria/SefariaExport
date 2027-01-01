"""The authors export: Sefaria's full author-name vocabulary, not just `he`.

These run without a Sefaria checkout or a Mongo instance — `run_authors_export`
imports `sefaria.system.database` lazily, so a stub module in `sys.modules` is
enough to pin the behaviour.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

from run_exports import (
    AUTHORS_EXPORT_FILENAME,
    _author_titles,
    _primary,
    run_authors_export,
)


class FakeCursor:
    """Mimics the chained `.find(...).sort(...)` the exporter uses."""

    def __init__(self, docs):
        self._docs = docs
        self.sort_calls = []

    def sort(self, spec):
        self.sort_calls.append(spec)
        key = spec[0][0]
        reverse = spec[0][1] == -1
        self._docs = sorted(self._docs, key=lambda d: d.get(key) or "", reverse=reverse)
        return self

    def __iter__(self):
        return iter(self._docs)


class FakeTopics:
    """Honours the projection, like pymongo — a field dropped from the
    projection must break the tests, not pass silently and then fail in CI."""

    def __init__(self, docs):
        self.docs = docs
        self.queries = []
        self.cursor = None

    def find(self, query, projection=None):
        self.queries.append((query, projection))
        matched = [d for d in self.docs if all(d.get(k) == v for k, v in query.items())]
        if projection:
            keep = {k for k, v in projection.items() if v and k != "_id"}
            matched = [{k: v for k, v in d.items() if k in keep} for d in matched]
        self.cursor = FakeCursor(matched)
        return self.cursor


class AuthorsExportTest(unittest.TestCase):
    def _install_fake_db(self, docs):
        topics = FakeTopics(docs)
        db = types.SimpleNamespace(topics=topics)
        mod = types.ModuleType("sefaria.system.database")
        mod.db = db
        pkg = types.ModuleType("sefaria")
        system = types.ModuleType("sefaria.system")
        for name, m in (
            ("sefaria", pkg),
            ("sefaria.system", system),
            ("sefaria.system.database", mod),
        ):
            self.addCleanup(sys.modules.pop, name, None)
            sys.modules[name] = m
        return topics

    def _run(self, docs):
        topics = self._install_fake_db(docs)
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("SEFARIA_EXPORT_PATH")
            os.environ["SEFARIA_EXPORT_PATH"] = tmp
            try:
                run_authors_export()
                path = Path(tmp) / AUTHORS_EXPORT_FILENAME
                return json.loads(path.read_text(encoding="utf-8")), topics
            finally:
                if old is None:
                    os.environ.pop("SEFARIA_EXPORT_PATH", None)
                else:
                    os.environ["SEFARIA_EXPORT_PATH"] = old

    # --- the point of the whole change: honorific forms survive ---

    def test_honorific_and_acronym_forms_are_exported(self):
        out, _ = self._run([
            {
                "slug": "nissim-of-gerona",
                "subclass": "author",
                "titles": [
                    {"text": "Nissim of Gerona", "lang": "en", "primary": True},
                    {"text": "נסים מגירונה", "lang": "he", "primary": True},
                    {"text": 'רבנו נסים מגירונה (ר"ן)', "lang": "he"},
                    {"text": 'ר"ן', "lang": "he"},
                ],
            },
        ])
        self.assertEqual(1, len(out))
        rec = out[0]
        self.assertEqual("nissim-of-gerona", rec["slug"])
        self.assertEqual("נסים מגירונה", rec["primaryHe"])
        self.assertEqual("Nissim of Gerona", rec["primaryEn"])
        texts = [t["text"] for t in rec["titles"]]
        self.assertIn('רבנו נסים מגירונה (ר"ן)', texts)
        self.assertIn('ר"ן', texts)

    def test_only_author_topics_are_queried(self):
        _, topics = self._run([
            {"slug": "a", "subclass": "author", "titles": [{"text": "א", "lang": "he"}]},
            {"slug": "prayer", "subclass": "concept", "titles": [{"text": "Prayer", "lang": "en"}]},
        ])
        query, projection = topics.queries[0]
        self.assertEqual({"subclass": "author"}, query)
        self.assertEqual(0, projection["_id"])

    # --- determinism: the archive must be reproducible across runs ---

    def test_records_are_sorted_by_slug(self):
        """Sorted in Python, so document order out of Mongo cannot leak in."""
        out, topics = self._run([
            {"slug": "zzz", "subclass": "author", "titles": [{"text": "ז", "lang": "he"}]},
            {"slug": "aaa", "subclass": "author", "titles": [{"text": "א", "lang": "he"}]},
            {"slug": "mmm", "subclass": "author", "titles": [{"text": "מ", "lang": "he"}]},
        ])
        self.assertEqual(["aaa", "mmm", "zzz"], [r["slug"] for r in out])
        self.assertEqual([], topics.cursor.sort_calls)

    def test_titles_order_is_stable_primary_first(self):
        titles = _author_titles({
            "titles": [
                {"text": "b", "lang": "he"},
                {"text": "a", "lang": "he"},
                {"text": "z", "lang": "he", "primary": True},
                {"text": "c", "lang": "en"},
            ],
        })
        self.assertEqual(
            [("z", "he"), ("c", "en"), ("a", "he"), ("b", "he")],
            [(t["text"], t["lang"]) for t in titles],
        )

    # --- hygiene ---

    def test_blank_and_duplicate_titles_are_dropped(self):
        titles = _author_titles({
            "titles": [
                {"text": "  ", "lang": "he"},
                {"text": "", "lang": "he"},
                {"text": " א ", "lang": "he"},
                {"text": "א", "lang": "he"},
                {"text": "א", "lang": "en"},
            ],
        })
        self.assertEqual([("א", "en"), ("א", "he")], [(t["text"], t["lang"]) for t in titles])

    def test_author_with_no_usable_title_is_skipped(self):
        out, _ = self._run([
            {"slug": "keeps", "subclass": "author", "titles": [{"text": "א", "lang": "he"}]},
            {"slug": "empty", "subclass": "author", "titles": [{"text": "  ", "lang": "he"}]},
            {"slug": "none", "subclass": "author"},
        ])
        self.assertEqual(["keeps"], [r["slug"] for r in out])

    def test_author_with_no_slug_is_skipped(self):
        out, _ = self._run([
            {"slug": "", "subclass": "author", "titles": [{"text": "א", "lang": "he"}]},
            {"slug": "ok", "subclass": "author", "titles": [{"text": "ב", "lang": "he"}]},
        ])
        self.assertEqual(["ok"], [r["slug"] for r in out])

    def test_primary_falls_back_to_first_title_in_language(self):
        """With no primary flag, the first title *in sorted order* wins.

        `_primary` is only ever called on `_author_titles` output, so the input
        is already sorted by (not primary, lang, text) — feeding it raw
        document order would document a fallback the real path never takes.
        """
        titles = _author_titles({
            "titles": [
                {"text": "שני", "lang": "he", "primary": False},
                {"text": "ראשון", "lang": "he", "primary": False},
            ],
        })
        self.assertEqual("ראשון", _primary(titles, "he"))
        self.assertEqual("", _primary(titles, "en"))

    # --- fail loudly ---

    def test_empty_result_raises_instead_of_writing_an_empty_file(self):
        self._install_fake_db([
            {"slug": "prayer", "subclass": "concept", "titles": [{"text": "Prayer", "lang": "en"}]},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["SEFARIA_EXPORT_PATH"] = tmp
            try:
                with self.assertRaises(RuntimeError):
                    run_authors_export()
                self.assertFalse((Path(tmp) / AUTHORS_EXPORT_FILENAME).exists())
            finally:
                os.environ.pop("SEFARIA_EXPORT_PATH", None)


if __name__ == "__main__":
    unittest.main()


class AuthorsExportFailLoudTest(AuthorsExportTest):
    """The export must refuse to ship a file that silently lost every name."""

    def test_records_without_any_hebrew_title_raise(self):
        self._install_fake_db([
            # A plausible upstream language-code change: nothing is tagged `he`.
            {"slug": "a", "subclass": "author",
             "titles": [{"text": "A", "lang": "he-IL", "primary": True}]},
            {"slug": "b", "subclass": "author",
             "titles": [{"text": "B", "lang": "en", "primary": True}]},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["SEFARIA_EXPORT_PATH"] = tmp
            try:
                with self.assertRaises(RuntimeError) as cm:
                    run_authors_export()
                self.assertIn("Hebrew", str(cm.exception))
                self.assertFalse((Path(tmp) / AUTHORS_EXPORT_FILENAME).exists())
            finally:
                os.environ.pop("SEFARIA_EXPORT_PATH", None)

    def test_one_hebrew_title_is_enough_to_pass(self):
        out, _ = self._run([
            {"slug": "a", "subclass": "author", "titles": [{"text": "A", "lang": "en"}]},
            {"slug": "b", "subclass": "author", "titles": [{"text": "ב", "lang": "he"}]},
        ])
        self.assertEqual(["a", "b"], [r["slug"] for r in out])
        self.assertEqual("", out[0]["primaryHe"])
        self.assertEqual("ב", out[1]["primaryHe"])


class AuthorsExportRobustnessTest(AuthorsExportTest):
    """The dump holds documents that never went through Topic._normalize()."""

    def test_malformed_titles_are_skipped_not_crashed(self):
        for bad in ({"a": 1}, "not a list", 5, None):
            with self.subTest(titles=bad):
                self.assertEqual([], _author_titles({"titles": bad}))

    def test_non_dict_title_entries_are_skipped(self):
        titles = _author_titles({
            "titles": ["a bare string", None, 7, {"text": "א", "lang": "he"}],
        })
        self.assertEqual([("א", "he")], [(t["text"], t["lang"]) for t in titles])

    def test_non_string_text_and_lang_are_coerced(self):
        titles = _author_titles({"titles": [{"text": 1948, "lang": 7}]})
        self.assertEqual([("1948", "7")], [(t["text"], t["lang"]) for t in titles])

    def test_a_malformed_author_does_not_sink_the_export(self):
        out, _ = self._run([
            {"slug": "broken", "subclass": "author", "titles": "not a list"},
            {"slug": "fine", "subclass": "author", "titles": [{"text": "א", "lang": "he"}]},
        ])
        self.assertEqual(["fine"], [r["slug"] for r in out])

    def test_disambiguation_is_kept(self):
        """Two people share a name; this is what tells them apart."""
        titles = _author_titles({
            "titles": [{"text": "יוסף קארו", "lang": "he", "disambiguation": "the Beit Yosef"}],
        })
        self.assertEqual("the Beit Yosef", titles[0]["disambiguation"])

    def test_disambiguation_absent_means_key_absent(self):
        titles = _author_titles({"titles": [{"text": "א", "lang": "he"}]})
        self.assertNotIn("disambiguation", titles[0])

    def test_output_is_byte_identical_across_runs(self):
        """The release chain and changelog depend on a reproducible archive."""
        docs = [
            {"slug": "b", "subclass": "author", "titles": [
                {"text": "ב", "lang": "he", "primary": True},
                {"text": 'רב"ב', "lang": "he"},
                {"text": "B", "lang": "en", "primary": True},
            ]},
            {"slug": "a", "subclass": "author", "titles": [
                {"text": "א", "lang": "he", "primary": True},
            ]},
        ]
        first = json.dumps(self._run(docs)[0], ensure_ascii=False, sort_keys=False)
        second = json.dumps(self._run(list(reversed(docs)))[0], ensure_ascii=False, sort_keys=False)
        self.assertEqual(first, second)

    def test_projection_keeps_the_fields_the_writer_needs(self):
        _, topics = self._run([
            {"slug": "a", "subclass": "author", "titles": [{"text": "א", "lang": "he"}]},
        ])
        _query, projection = topics.queries[0]
        self.assertEqual({"slug": 1, "titles": 1, "properties": 1, "_id": 0}, projection)


class AuthorsChangelogVisibilityTest(unittest.TestCase):
    """authors.json must not fall into the changelog's unreported 'other' bucket."""

    def test_classified_as_authors_not_other(self):
        from generate_changelog import classify

        self.assertEqual(("authors", "authors.json"), classify("authors.json"))
        self.assertEqual(("authors", "authors.json"), classify("./authors.json"))

    def test_a_change_to_author_names_is_reported(self):
        from generate_changelog import non_book_counts

        sha_a, sha_b = "a" * 64, "b" * 64
        _links, _versions, _toc, authors = non_book_counts(
            {"authors.json": sha_a}, {"authors.json": sha_b}
        )
        self.assertTrue(authors)

    def test_an_unchanged_authors_file_is_not_reported(self):
        from generate_changelog import non_book_counts

        sha = "a" * 64
        _links, _versions, _toc, authors = non_book_counts(
            {"authors.json": sha}, {"authors.json": sha}
        )
        self.assertFalse(authors)

    def test_a_new_authors_file_is_reported(self):
        from generate_changelog import non_book_counts

        _links, _versions, _toc, authors = non_book_counts({}, {"authors.json": "a" * 64})
        self.assertTrue(authors)


class FakeIndex:
    def __init__(self, authors):
        self.authors = authors

    def distinct(self, field):
        assert field == "authors"
        return list(self.authors)


class AuthorsUpstreamFieldsTest(AuthorsExportTest):
    """kdroidFilter/SefariaExport's reader (SefariaAuthorTopics) reads `heTitles`
    and the life data from the same file, so every record carries them too."""

    def _run_with_index(self, docs, referenced):
        index = FakeIndex(referenced)
        original = self._install_fake_db

        def install(d):
            topics = original(d)
            sys.modules["sefaria.system.database"].db.index = index
            return topics

        self._install_fake_db = install
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out, _ = self._run(docs)
        return out, buf.getvalue()

    def test_records_carry_upstream_fields(self):
        out, _ = self._run_with_index([
            {
                "slug": "rashi",
                "subclass": "author",
                "titles": [
                    {"text": "Rashi", "lang": "en", "primary": True},
                    {"text": 'רש"י', "lang": "he", "primary": True},
                    {"text": " רבי שלמה יצחקי ", "lang": "he"},
                    {"text": 'רש"י', "lang": "he"},
                ],
                "properties": {
                    "birthYear": {"value": 1040, "dataSource": "x"},
                    "deathYear": {"value": 1105},
                    "deathYearIsApprox": {"value": False},
                    "era": {"value": "RI"},
                },
            },
        ], ["rashi"])
        rec = out[0]
        self.assertEqual(["רש\"י", "רבי שלמה יצחקי"], rec["heTitles"])
        self.assertEqual(1040, rec["birthYear"])
        self.assertIsNone(rec["birthYearIsApprox"])
        self.assertEqual(1105, rec["deathYear"])
        self.assertIs(False, rec["deathYearIsApprox"])
        self.assertEqual("RI", rec["era"])
        # The fork's own fields are unchanged.
        self.assertEqual('רש"י', rec["primaryHe"])
        self.assertEqual("Rashi", rec["primaryEn"])

    def test_malformed_properties_become_null(self):
        out, _ = self._run_with_index([
            {"slug": "a", "subclass": "author", "titles": [{"text": "א", "lang": "he"}],
             "properties": ["not", "a", "dict"]},
            {"slug": "b", "subclass": "author", "titles": [{"text": "ב", "lang": "he"}],
             "properties": {"birthYear": 5, "era": {"value": {"$date": 1}}}},
        ], ["a", "b"])
        for rec in out:
            for name in ("birthYear", "birthYearIsApprox", "deathYear", "deathYearIsApprox", "era"):
                self.assertIsNone(rec[name], (rec["slug"], name))

    def test_book_authors_outside_the_selection_are_named_not_added(self):
        out, log = self._run_with_index([
            {"slug": "a", "subclass": "author", "titles": [{"text": "א", "lang": "he"}]},
        ], ["a", "not-an-author-topic"])
        self.assertEqual(["a"], [r["slug"] for r in out])
        self.assertIn("1 of 2 author slugs", log)
        self.assertIn("not-an-author-topic", log)

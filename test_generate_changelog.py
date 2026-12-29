"""Tests for the display (forum) copy of the changelog and its blacklist filtering.

The display run must hide exactly what SeforimLibrary will not import (title, path
and author blacklists), and must still announce a book that escaped the blacklist
because Sefaria renamed or moved it.  The machine run must stay unfiltered.
"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import generate_changelog as gc
import issue8_baseline


def sha(n):
    return f"{n:064x}"


class Fixture:
    """Two manifests, two titles maps and a current export with schemas + authors.json."""

    def __init__(self, root):
        self.root = Path(root)
        self.exports = self.root / "exports"
        (self.exports / "schemas").mkdir(parents=True)
        self.old, self.new = {}, {}
        self.old_titles, self.new_titles = {}, {}
        self.lists = {}

    def book(self, side, category, en, he, digest, merged=None):
        manifest, titles = (self.old, self.old_titles) if side == "old" else (self.new, self.new_titles)
        manifest[f"./json/{category}/{en}/merged.json"] = sha(digest)
        titles[en] = he
        if side == "new":
            path = self.exports / "json" / category / en / "merged.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            doc = {"title": en, "heTitle": he, "categories": category.split("/"), "text": []}
            path.write_text(json.dumps(merged if merged is not None else doc, ensure_ascii=False),
                            encoding="utf-8")

    def version(self, category, en, filename, title, **fields):
        rel = f"json/{category}/{en}/{filename}.json"
        self.new[f"./{rel}"] = sha(1000 + len(self.new))
        path = self.exports / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = {"versionTitle": title, "language": "he", "actualLanguage": "he", "text": [], **fields}
        path.write_text(json.dumps({k: v for k, v in doc.items() if v is not None}, ensure_ascii=False),
                        encoding="utf-8")

    def schema(self, en, he, he_categories, authors=(), file_name=None):
        doc = {"title": en, "heTitle": he, "authors": [dict(a) for a in authors],
               "schema": {"title": en, "heTitle": he}}
        if he_categories is not None:
            doc["heCategories"] = list(he_categories)
        if he is None:
            del doc["heTitle"], doc["schema"]["heTitle"]
        path = self.exports / "schemas" / ((file_name or en.replace(" ", "_")) + ".json")
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def authors_json(self, records):
        (self.exports / "authors.json").write_text(json.dumps(records, ensure_ascii=False),
                                                   encoding="utf-8")

    def blacklist(self, name, *lines):
        path = self.root / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.lists[name] = path

    def run(self, filtered=True, exports=True):
        def write(name, data):
            path = self.root / name
            if name.endswith(".txt"):
                path.write_text("".join(f"{v}  {k}\n" for k, v in sorted(data.items())), encoding="utf-8")
            else:
                path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            return str(path)

        out = self.root / "diff.json"
        argv = ["generate_changelog.py", write("old.txt", self.old), write("new.txt", self.new),
                str(self.root / "CHANGELOG.md"), "--new-tag", "new", "--old-tag", "old",
                "--json", str(out), "--titles", write("titles.json", self.new_titles),
                "--prev-titles", write("prev_titles.json", self.old_titles)]
        if exports:
            argv += ["--exports-dir", str(self.exports)]
        if filtered:
            for flag, name in (("--blacklist", "books.txt"), ("--authors-blacklist", "authors.txt")):
                if name in self.lists:
                    argv += [flag, str(self.lists[name])]
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("sys.argv", argv), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = gc.main()
        self.stdout, self.stderr = stdout.getvalue(), stderr.getvalue()
        self.changelog = (self.root / "CHANGELOG.md").read_text(encoding="utf-8") if code == 0 else ""
        return code, (json.loads(out.read_text(encoding="utf-8")) if code == 0 else None)


class DisplayFilterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Fixture(tmp.name)
        # One untouched book on both sides, so every diff has a baseline.
        self.f.book("old", "Tanakh/Torah", "Genesis", "בראשית", 1)
        self.f.book("new", "Tanakh/Torah", "Genesis", "בראשית", 1)
        self.f.schema("Genesis", "בראשית", ["תנ\"ך", "תורה"])

    def ens(self, diff, key):
        return [b.get("en", b.get("new_en")) for b in diff["books"][key]]

    def test_hebrew_rename_out_of_the_blacklist_is_announced(self):
        self.f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)
        self.f.book("new", "Musar", "Kav HaYashar", "ספר קב הישר", 2)
        self.f.schema("Kav HaYashar", "ספר קב הישר", ["מוסר"])
        self.f.blacklist("books.txt", "קב הישר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual([], diff["books"]["he_renamed"])
        [entry] = diff["books"]["previously_blocked"]
        self.assertEqual(("Kav HaYashar", "ספר קב הישר", "title", "קב הישר"),
                         (entry["en"], entry["he"], entry["reason"], entry["old_name"]))
        self.assertIn("No longer blacklisted", self.f.changelog)

    def test_english_rename_out_of_the_blacklist_is_announced(self):
        self.f.book("old", "Musar", "Kav Hayashar", "קב הישר", 3)
        self.f.book("new", "Musar", "Kav HaYashar HaShalem", "קב הישר השלם", 3)
        self.f.schema("Kav HaYashar HaShalem", "קב הישר השלם", ["מוסר"])
        self.f.blacklist("books.txt", "Kav Hayashar")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual([], diff["books"]["en_renamed"])
        self.assertEqual([], diff["books"]["added"])
        [entry] = diff["books"]["previously_blocked"]
        self.assertEqual(("Kav HaYashar HaShalem", "Kav Hayashar", "title", "Kav Hayashar"),
                         (entry["en"], entry["old_en"], entry["reason"], entry["old_name"]))

    def test_rename_into_the_blacklist_is_dropped_not_announced(self):
        self.f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)
        self.f.book("new", "Musar", "Kav HaYashar", "ספר קב הישר", 2)
        self.f.schema("Kav HaYashar", "ספר קב הישר", ["מוסר"])
        self.f.blacklist("books.txt", "ספר קב הישר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual([], diff["books"]["he_renamed"])
        self.assertEqual([], diff["books"]["previously_blocked"])

    def test_rename_outside_the_blacklist_stays_a_rename(self):
        self.f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)
        self.f.book("new", "Musar", "Kav HaYashar", "ספר קב הישר", 2)
        self.f.schema("Kav HaYashar", "ספר קב הישר", ["מוסר"])
        self.f.blacklist("books.txt", "ספר אחר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual(["Kav HaYashar"], self.ens(diff, "he_renamed"))
        self.assertEqual([], diff["books"]["previously_blocked"])

    def test_author_blacklist_matches_schema_names_and_authors_json_forms(self):
        self.f.book("new", "Musar", "Book A", "ספר א", 4)
        self.f.schema("Book A", "ספר א", ["מוסר"], [{"he": "פלוני אלמוני", "slug": "a"}])
        self.f.book("new", "Musar", "Book B", "ספר ב", 5)
        self.f.schema("Book B", "ספר ב", ["מוסר"], [{"he": "יוסף כהן", "slug": "b"}])
        self.f.book("new", "Musar", "Book C", "ספר ג", 6)
        self.f.schema("Book C", "ספר ג", ["מוסר"], [{"he": "שמעון לוי", "slug": "c"}])
        self.f.version("Musar", "Book A", "Some Edition", "Some Edition")
        self.f.authors_json([{"slug": "b", "titles": [{"lang": "he", "text": "הרב יוסף כהן"},
                                                      {"lang": "en", "text": "Yosef Cohen"}]}])
        self.f.blacklist("authors.txt", "פלוני אלמוני", "הרב יוסף כהן")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual(["Book C"], self.ens(diff, "added"))
        self.assertEqual([], diff["versions"]["added"])

    def test_an_author_without_a_hebrew_name_matches_by_his_other_names(self):
        for en in ("By Slug", "By English", "By Table"):
            self.f.book("new", "Musar", en, en, 7)
        self.f.schema("By Slug", "א", ["מוסר"], [{"he": "", "en": "Shai Agnon", "slug": "agnon"}])
        self.f.schema("By English", "ב", ["מוסר"], [{"en": "Someone", "slug": "x"}])
        self.f.schema("By Table", "ג", ["מוסר"], [{"he": " ", "en": "Joseph Albo", "slug": "joseph-albo"}])
        self.f.authors_json([{"slug": "agnon", "titles": [{"lang": "he", "text": "שי עגנון"}]}])
        self.f.blacklist("authors.txt", "שי עגנון", "Someone", "יוסף אלבו")
        _, diff = self.f.run()
        self.assertEqual([], self.ens(diff, "added"))

    def test_a_name_the_importer_passes_over_does_not_hide_a_book(self):
        """Hebrew, then the slug's table, then English: only the first one found is the author's name."""
        for en in ("Has Hebrew", "Has Table"):
            self.f.book("new", "Musar", en, en, 7)
        self.f.schema("Has Hebrew", "א", ["מוסר"], [{"he": "פלוני", "en": "Joseph Albo", "slug": "joseph-albo"}])
        self.f.schema("Has Table", "ב", ["מוסר"], [{"he": "", "en": "Nissim Gaon", "slug": "nissim-gaon"}])
        self.f.blacklist("authors.txt", "Joseph Albo", "יוסף אלבו", "Nissim Gaon")
        _, diff = self.f.run()
        self.assertEqual(["Has Hebrew", "Has Table"], self.ens(diff, "added"))

    def test_path_entry_matches_the_flattened_hebrew_path(self):
        self.f.book("new", "Talmud/Bavli", "Chiddushim", "חידושים", 7)
        self.f.schema("Chiddushim", "חידושים", ["תלמוד", "בבלי", "ראשונים"])
        self.f.book("new", "Talmud/Bavli", "Other", "אחר", 8)
        self.f.schema("Other", "אחר", ["תלמוד", "בבלי", "ראשונים"])
        self.f.blacklist("books.txt", "\\תלמוד\\בבלי\\ראשונים\\חידושים")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual(["Other"], self.ens(diff, "added"))

    def test_hebrew_rename_out_of_a_path_entry_is_announced_with_the_old_path(self):
        self.f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)
        self.f.book("new", "Musar", "Kav HaYashar", "ספר קב הישר", 2)
        self.f.schema("Kav HaYashar", "ספר קב הישר", ["מוסר"])
        self.f.blacklist("books.txt", "מוסר/קב הישר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        [entry] = diff["books"]["previously_blocked"]
        self.assertEqual(("path", "מוסר/קב הישר"), (entry["reason"], entry["old_name"]))

    def test_a_move_with_an_unrelated_path_entry_stays_a_move(self):
        self.f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)
        self.f.book("new", "Halakhah", "Kav HaYashar", "קב הישר", 2)
        self.f.schema("Kav HaYashar", "קב הישר", ["הלכה"])
        self.f.blacklist("books.txt", "מוסר/ספר אחר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual(["Kav HaYashar"], self.ens(diff, "moved"))
        self.assertEqual([], diff["books"]["previously_blocked"])

    def test_a_move_whose_old_title_is_a_path_leaf_is_announced_as_unknown(self):
        self.f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)
        self.f.book("new", "Halakhah", "Kav HaYashar", "קב הישר", 2)
        self.f.schema("Kav HaYashar", "קב הישר", ["הלכה"])
        self.f.blacklist("books.txt", "מוסר/קב הישר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual([], diff["books"]["moved"])
        [entry] = diff["books"]["previously_blocked"]
        self.assertEqual(("path-unknown", None), (entry["reason"], entry["old_name"]))
        self.assertIn("| 🔓 No longer blacklisted | 1 |", self.f.changelog)

    def test_removed_books_are_matched_by_title_only(self):
        self.f.book("old", "Musar", "Gone", "ספר שהוסר", 9)
        self.f.blacklist("books.txt", "ספר שהוסר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual([], diff["books"]["removed"])

    def test_machine_run_is_unfiltered_and_keeps_its_schema(self):
        self.f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)
        self.f.book("new", "Musar", "Kav HaYashar", "ספר קב הישר", 2)
        self.f.schema("Kav HaYashar", "ספר קב הישר", ["מוסר"])
        self.f.blacklist("books.txt", "קב הישר")
        code, diff = self.f.run(filtered=False)
        self.assertEqual(0, code)
        self.assertEqual({"added", "removed", "he_renamed", "en_renamed", "moved", "content_changed"},
                         set(diff["books"]))
        self.assertEqual(["Kav HaYashar"], self.ens(diff, "he_renamed"))

    def test_author_or_path_entries_without_the_export_warn_and_are_skipped(self):
        self.f.book("new", "Musar", "Book A", "ספר א", 4)
        self.f.blacklist("authors.txt", "פלוני אלמוני")
        self.f.blacklist("books.txt", "מוסר/ספר א")
        code, diff = self.f.run(exports=False)
        self.assertEqual(0, code)
        self.assertIn("::warning::", self.f.stdout)
        self.assertEqual(["Book A"], self.ens(diff, "added"))

    def test_a_book_without_a_usable_schema_is_not_imported_and_dropped(self):
        self.f.book("new", "Musar", "No Schema", "בלי סכמה", 10)
        self.f.book("new", "Musar", "No Text", "בלי טקסט", 11, merged={"title": "No Text"})
        self.f.schema("No Text", "בלי טקסט", ["מוסר"])
        self.f.blacklist("books.txt", "ספר אחר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual([], diff["books"]["added"])
        self.assertIn("::warning::2 book(s)", self.f.stdout)

    def test_malformed_authors_json_warns_and_skips_author_filtering(self):
        self.f.book("new", "Musar", "Book A", "ספר א", 4)
        self.f.schema("Book A", "ספר א", ["מוסר"], [{"he": "פלוני אלמוני", "slug": "a"}])
        (self.f.exports / "authors.json").write_text("{not json", encoding="utf-8")
        self.f.blacklist("authors.txt", "פלוני אלמוני")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertIn("::warning::authors.json", self.f.stdout)
        self.assertEqual(["Book A"], self.ens(diff, "added"))

    def test_schema_is_resolved_by_normalized_title_before_file_name(self):
        self.f.book("new", "Musar", "Sefer Chasidim", "ספר חסידים", 12)
        self.f.schema("Sefer Chasidim", "ספר חסידים", ["מוסר"], file_name="Other_File")
        self.f.blacklist("books.txt", "ספר אחר")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual(["Sefer Chasidim"], self.ens(diff, "added"))
        self.assertNotIn("would not import", self.f.stdout)

    def test_missing_he_title_and_categories_fall_back_like_parse_book_file(self):
        merged = {"title": "Tomer Devorah", "heTitle": "תומר דבורה", "categories": ["Musar"], "text": []}
        self.f.book("new", "Musar", "Tomer Devorah", "תומר דבורה", 13, merged=merged)
        self.f.schema("Tomer Devorah", None, None)
        self.f.blacklist("books.txt", "Musar/תומר דבורה")
        code, diff = self.f.run()
        self.assertEqual(0, code)
        self.assertEqual([], diff["books"]["added"])
        self.assertNotIn("would not import", self.f.stdout)
        self.assertIn("dropped 1 book entry", self.f.stdout)

    def test_title_blacklist_alone_still_works_without_the_export(self):
        self.f.book("new", "Musar", "Kav HaYashar", "קב הישר", 2)
        self.f.blacklist("books.txt", "קב הישר")
        code, diff = self.f.run(exports=False)
        self.assertEqual(0, code)
        self.assertEqual([], diff["books"]["added"])


class NewVersionsTest(unittest.TestCase):
    """A new edition is announced only when SefariaVersionsImporter would write a row for it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Fixture(tmp.name)
        for en, he in (("Genesis", "בראשית"), ("Tafsir Rasag", "תפסיר רס\"ג")):
            for side in ("old", "new"):
                self.f.book(side, "Tanakh", en, he, 1)
            self.f.schema(en, he, ["תנ\"ך"])
        self.f.blacklist("books.txt", "ספר אחר")

    def announced(self, **run):
        code, diff = self.f.run(**run)
        self.assertEqual(0, code)
        return [(v["book_he"], v["version"], v["exact"]) for v in diff["versions"]["added"]]

    def test_the_two_foreign_editions_announced_on_2026_12_29_are_not(self):
        arabic = ("Eliyahu Freedman's Rendering of the Judeo-Arabic in the Classical Arabic Script [ar]")
        english = "Eliyahu Freedman's English Translation of the Judeo Arabic"
        self.f.version("Tanakh", "Genesis", "arabic", arabic, actualLanguage="ar")
        self.f.version("Tanakh", "Tafsir Rasag", "english", english, actualLanguage="en")
        self.f.version("Tanakh", "Genesis", "hebrew", "Mikraot Gedolot")
        self.assertEqual([("בראשית", "Mikraot Gedolot", True)], self.announced())
        self.assertIn(f"Genesis | {arabic} (actualLanguage=ar)", self.f.stdout)
        self.assertIn(f"Tafsir Rasag | {english} (actualLanguage=en)", self.f.stdout)

    def test_yiddish_and_judeo_arabic_are_foreign_like_in_the_importer(self):
        for code in ("yi", "jrb"):
            self.f.version("Tanakh", "Genesis", code, f"Edition {code}", actualLanguage=code)
        self.assertEqual([], self.announced())

    def test_files_the_importer_cannot_use_are_not_announced(self):
        self.f.version("Tanakh", "Genesis", "no-text", "No text", text=None)
        self.f.version("Tanakh", "Genesis", "no-title", None)
        self.f.version("Tanakh", "Genesis", "broken", "Broken")
        (self.f.exports / "json/Tanakh/Genesis/broken.json").write_text("{", encoding="utf-8")
        self.assertEqual([], self.announced())

    def test_a_missing_language_is_announced_with_a_warning_because_the_build_fails_on_it(self):
        self.f.version("Tanakh", "Genesis", "unknown", "Unknown language", actualLanguage=None)
        self.assertEqual([("בראשית", "Unknown language", True)], self.announced())
        self.assertIn("::warning::", self.f.stdout)
        self.assertIn("no actualLanguage", self.f.stdout)

    def test_an_edition_whose_file_is_not_there_to_read_is_still_announced(self):
        self.f.version("Tanakh", "Genesis", "gone", "Gone")
        (self.f.exports / "json/Tanakh/Genesis/gone.json").unlink()
        self.assertEqual([("בראשית", "gone", False)], self.announced())

    def test_the_machine_run_keeps_foreign_editions(self):
        self.f.version("Tanakh", "Genesis", "arabic", "Arabic", actualLanguage="ar")
        self.assertEqual([("בראשית", "Arabic", True)], self.announced(filtered=False))


class NormalizationTest(unittest.TestCase):
    def test_title_keys_collapse_only_java_whitespace(self):
        self.assertEqual("a b c", gc.normalize_title_key(" A \t B_C "))
        self.assertEqual("a\u00a0b", gc.normalize_title_key("a\u00a0b"))

    def test_path_entries_follow_normalize_priority_entry(self):
        self.assertEqual("תלמוד בבלי/ראשונים/חי״ד",
                         gc.normalize_path_entry("/תלמוד/בבלי/ ראשונים //חי\"ד"))
        self.assertEqual("תלמוד ירושלמי/א", gc.book_path(["תלמוד", "ירושלמי"], "א"))


class CombinedRunTest(unittest.TestCase):
    """--forum-md: one process, unfiltered machine copy + filtered display copy."""

    def test_machine_outputs_equal_a_separate_unfiltered_run(self):
        with tempfile.TemporaryDirectory() as directory:
            f = Fixture(directory)
            f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)
            f.book("new", "Musar", "Kav HaYashar", "ספר קב הישר", 3)
            f.schema("Kav HaYashar", "ספר קב הישר", ["מוסר"])
            f.book("new", "Musar", "Blocked", "חסום", 4)
            f.schema("Blocked", "חסום", ["מוסר"])
            f.blacklist("books.txt", "חסום")
            root = Path(directory)
            for name, data in (("old.txt", f.old), ("new.txt", f.new)):
                (root / name).write_text("".join(f"{v}  {k}\n" for k, v in sorted(data.items())), encoding="utf-8")
            (root / "titles.json").write_text(json.dumps(f.new_titles, ensure_ascii=False), encoding="utf-8")
            (root / "prev.json").write_text(json.dumps(f.old_titles, ensure_ascii=False), encoding="utf-8")
            common = [str(root / "old.txt"), str(root / "new.txt")]
            tail = ["--new-tag", "n", "--old-tag", "o", "--titles", str(root / "titles.json"),
                    "--prev-titles", str(root / "prev.json"), "--exports-dir", str(f.exports)]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(0, gc.main(common + [str(root / "single.md"), "--json", str(root / "single.json")] + tail))
                self.assertEqual(0, gc.main(common + [str(root / "display-single.md"), "--json",
                                                      str(root / "display-single.json"), "--short-md",
                                                      str(root / "notes-single.md"), "--blacklist",
                                                      str(root / "books.txt")] + tail))
                self.assertEqual(0, gc.main(common + [str(root / "machine.md"), "--json", str(root / "machine.json"),
                                                      "--forum-md", str(root / "display.md"), "--forum-json",
                                                      str(root / "display.json"), "--forum-short-md",
                                                      str(root / "notes.md"), "--blacklist",
                                                      str(root / "books.txt")] + tail))
            for single, combined in (("single.md", "machine.md"), ("single.json", "machine.json"),
                                     ("display-single.md", "display.md"), ("display-single.json", "display.json"),
                                     ("notes-single.md", "notes.md")):
                self.assertEqual((root / single).read_bytes(), (root / combined).read_bytes(), combined)
            machine = json.loads((root / "machine.json").read_text(encoding="utf-8"))
            self.assertIn("Blocked", [b["en"] for b in machine["books"]["added"]])
            self.assertNotIn("previously_blocked", machine["books"])

    def test_ambiguous_flag_combinations_are_rejected(self):
        for extra in (["--forum-json", "x"], ["--forum-short-md", "x"],
                      ["--forum-md", "x", "--short-md", "y"]):
            with self.subTest(extra), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    gc.main(["a", "b", "c", "--new-tag", "n", *extra])


FAKE_GH = r'''#!/usr/bin/env python3
import os, shutil, sys
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(" ".join(args) + "\n")
if args[:2] != ["release", "download"]:
    sys.exit(3)
tag, patterns, output, directory, i = args[2], [], None, None, 3
while i < len(args):
    if args[i] in ("-p", "--pattern"):
        patterns.append(args[i + 1])
    elif args[i] in ("-O", "--output"):
        output = args[i + 1]
    elif args[i] in ("-D", "--dir"):
        directory = args[i + 1]
    else:
        sys.exit(3)
    i += 2
source = os.path.join(os.environ["FAKE_GH_ASSETS"], tag)
found = [p for p in patterns if os.path.isfile(os.path.join(source, p))]
if not found:
    sys.exit(1)
for pattern in found:
    shutil.copyfile(os.path.join(source, pattern), output or os.path.join(directory, pattern))
'''

SCRIPT_FILES = ("22_generate_changelog.sh", "generate_changelog.py", "release_contract.py")


class StageDifferentialTest(unittest.TestCase):
    """The whole changelog stage, old (two runs, two downloads) vs new, byte for byte."""

    PREV_TAG = "2026-11-26_17-15-45846886986-1"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.baseline = self.root / "baseline"
        self.baseline.mkdir()
        for name in SCRIPT_FILES:
            issue8_baseline.write_baseline(name, self.baseline)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH)
        (bin_dir / "gh").chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def corpus(self, name):
        """A rich current export and previous release: every change class at once."""
        f = Fixture(self.root / name)
        for side in ("old", "new"):
            f.book(side, "Tanakh/Torah", "Genesis", "בראשית", 1)
        f.schema("Genesis", "בראשית", ["תנ\"ך", "תורה"])
        f.book("old", "Musar", "Kav HaYashar", "קב הישר", 2)               # he-rename out of the blacklist
        f.book("new", "Musar", "Kav HaYashar", "ספר קב הישר", 2)
        f.schema("Kav HaYashar", "ספר קב הישר", ["מוסר"])
        f.book("old", "Musar", "Old English", "שם", 3)                     # en-rename (same sha)
        f.book("new", "Musar", "New English", "שם", 3)
        f.schema("New English", "שם", ["מוסר"])
        f.book("old", "Halakhah", "Mover", "נע", 4)                        # move + content change
        f.book("new", "Halakhah/Later", "Mover", "נע", 5)
        f.schema("Mover", "נע", ["הלכה", "אחרונים"])
        f.book("old", "Musar", "Changed", "משתנה", 6)                      # content change
        f.book("new", "Musar", "Changed", "משתנה", 7)
        f.schema("Changed", "משתנה", ["מוסר"])
        f.book("old", "Musar", "Gone", "נעלם", 8)                          # removed
        f.book("new", "Musar", "Fresh", "חדש", 9)                          # added
        f.schema("Fresh", "חדש", ["מוסר"], [{"he": "שמעון לוי", "slug": "c"}])
        f.book("new", "Musar", "Blocked", "חסום", 10)                      # added, title-blacklisted
        f.schema("Blocked", "חסום", ["מוסר"])
        f.book("new", "Musar", "By Author", "מחבר", 11)                    # added, author-blacklisted
        f.schema("By Author", "מחבר", ["מוסר"], [{"he": "יוסף כהן", "slug": "b"}])
        f.book("new", "Talmud/Bavli", "Chiddushim", "חידושים", 12)         # added, path-blacklisted
        f.schema("Chiddushim", "חידושים", ["תלמוד", "בבלי", "ראשונים"])
        f.book("new", "Musar", "No Schema", "בלי", 13)                      # not importable
        f.version("Musar", "Fresh", "Some Edition", "Some Edition")
        f.version("Musar", "Fresh", "Black Edition", "Black Edition")
        f.version("Musar", "Changed", "Unreadable", "x")
        (f.exports / "json" / "Musar" / "Changed" / "Unreadable.json").unlink()
        f.authors_json([{"slug": "b", "titles": [{"lang": "he", "text": "הרב יוסף כהן"}]}])
        lists = {
            "books_blacklist.txt": "\ufeff# comment\nחסום\n\\תלמוד\\בבלי\\ראשונים\\חידושים\nקב הישר\n",
            "authors_blacklist.txt": "הרב יוסף כהן\n",
            "black_versions.txt": "Black Edition\nFresh | Other\n",
        }
        for list_name, text in lists.items():
            (f.root / list_name).write_text(text, encoding="utf-8")
        return f

    def prepare(self, workdir, source_dir, f, previous):
        workdir.mkdir()
        for name in SCRIPT_FILES:
            shutil.copy2(source_dir / name, workdir / name)
        write_manifest = lambda path, data: path.write_text(
            "".join(f"{v}  {k}\n" for k, v in sorted(data.items())), encoding="utf-8")
        write_manifest(workdir / "manifest.txt", f.new)
        (workdir / "titles.json").write_text(json.dumps(f.new_titles, ensure_ascii=False), encoding="utf-8")
        shutil.copytree(f.exports, workdir / "exports")
        assets = self.root / f"assets-{workdir.name}" / self.PREV_TAG
        assets.mkdir(parents=True)
        if previous:
            write_manifest(assets / "manifest.txt", f.old)
            (assets / "titles.json").write_text(json.dumps(f.old_titles, ensure_ascii=False), encoding="utf-8")
            describe = lambda path: {"name": path.name, "size": path.stat().st_size,
                                     "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            (workdir / "previous-release").mkdir()
            (workdir / "previous-release" / "release_metadata.json").write_text(json.dumps(
                {"manifest": describe(assets / "manifest.txt"), "titles": describe(assets / "titles.json")}))
        return assets.parent

    def run_stage(self, workdir, assets, f, previous, lists_available, exports=True):
        log = workdir.parent / f"{workdir.name}.gh.log"
        url = lambda name: (f.root / name).as_uri() if lists_available else (f.root / "missing" / name).as_uri()
        env = {
            **os.environ, "PATH": self.path, "FAKE_GH_LOG": str(log), "FAKE_GH_ASSETS": str(assets),
            "GITHUB_WORKSPACE": str(workdir), "TS_STAMP": "2026-12-03_17-18-47136540548-1",
            "PREVIOUS_TAG": self.PREV_TAG if previous else "",
            "BOOKS_BLACKLIST_URL": url("books_blacklist.txt"),
            "AUTHORS_BLACKLIST_URL": url("authors_blacklist.txt"),
            "VERSIONS_BLACKLIST_URL": url("black_versions.txt"),
        }
        if not exports:
            env["SEFARIA_EXPORT_PATH"] = str(workdir / "no-exports")
        completed = subprocess.run(["bash", str(workdir / "22_generate_changelog.sh")], cwd=workdir, env=env,
                                   capture_output=True, text=True)
        outputs = {}
        for path in sorted(workdir.rglob("*")):
            relative = path.relative_to(workdir).as_posix()
            if path.is_file() and relative not in SCRIPT_FILES and "__pycache__" not in relative \
                    and not relative.startswith("exports/"):
                outputs[relative] = path.read_bytes()
        calls = log.read_text().splitlines() if log.exists() else []
        return completed.returncode, outputs, calls, completed.stdout + completed.stderr

    def test_every_output_file_is_byte_identical_to_the_two_run_stage(self):
        here = Path(__file__).resolve().parent
        scenarios = [
            ("previous-with-lists", True, True, True),
            ("previous-lists-unreachable", True, False, True),
            ("initial-with-lists", False, True, True),
            ("initial-no-lists", False, False, True),
            ("previous-no-exports", True, True, False),
        ]
        machine = {}
        for name, previous, lists_available, exports in scenarios:
            with self.subTest(name):
                f = self.corpus(name)
                old_dir, new_dir = self.root / f"{name}-old", self.root / f"{name}-new"
                old_assets = self.prepare(old_dir, self.baseline, f, previous)
                new_assets = self.prepare(new_dir, here, f, previous)
                old = self.run_stage(old_dir, old_assets, f, previous, lists_available, exports)
                new = self.run_stage(new_dir, new_assets, f, previous, lists_available, exports)
                self.assertEqual(0, old[0], old[3])
                self.assertEqual(0, new[0], new[3])
                self.assertEqual(sorted(old[1]), sorted(new[1]))
                for output in old[1]:
                    self.assertEqual(old[1][output], new[1][output], f"{name}: {output}")
                for required in ("changelog_diff.json", "CHANGELOG.machine.md", "forum_changelog_diff.json",
                                 "CHANGELOG.md", "RELEASE_NOTES.md"):
                    self.assertIn(required, new[1])
                self.assertEqual(2 if previous else 0, len(old[2]))
                self.assertEqual(1 if previous else 0, len(new[2]))
                if previous and exports:
                    machine[lists_available] = (new[1]["changelog_diff.json"], new[1]["CHANGELOG.machine.md"])
                    if lists_available:
                        # The display copy really was filtered in this scenario.
                        self.assertNotEqual(new[1]["changelog_diff.json"], new[1]["forum_changelog_diff.json"])
        # A blacklist fetch failure does not change a single machine byte.
        self.assertEqual(machine[True], machine[False])

    def test_previous_asset_missing_from_the_release_still_fails(self):
        f = self.corpus("missing-asset")
        workdir = self.root / "missing-asset-new"
        assets = self.prepare(workdir, Path(__file__).resolve().parent, f, True)
        (assets / self.PREV_TAG / "titles.json").unlink()
        code, _, _, output = self.run_stage(workdir, assets, f, True, True)
        self.assertNotEqual(0, code)
        self.assertIn("not a regular file", output)


if __name__ == "__main__":
    unittest.main()

"""What of SeforimLibrary's decisions the forum post is told, what they are made from, and where its script runs."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import selection_report


def path(book, file="merged", folder="Halakhah"):
    return f"./json/{folder}/{book}/{file}.json"


def edition(title, decision, registered=False, language="he", file=None):
    return {"title": title, "file": f"{title}.json" if file is None else file, "registered": registered,
            "language": language, "decision": decision, "rule": "כלל"}


def author(name, slug, decision="undecided"):
    return {"he": name, "slug": slug, "decision": decision}


def book(en, decision, registered=False, editions=(), authors=()):
    return {"path": path(en)[2:], "en": en, "he": f"{en} he", "category": "הלכה", "authors": list(authors),
            "registered": registered, "decision": decision, "rule": "כלל", "held": False,
            "text_from": None, "editions": list(editions)}


def mark_reach(books, approved_books=(), approved_authors=(), hebrew_titles=None):
    """hebrew_titles: {(book, edition): versionTitleInHebrew} of the files in the export"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name, lines in (("books_whitelist.txt", approved_books), ("authors_whitelist.txt", approved_authors)):
            (root / name).write_text("\n".join(("# comment", *lines)), encoding="utf-8")
        for item in books:
            for version in item["editions"]:
                file = root / Path(item["path"]).with_name(version["file"] or "none.json")
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(json.dumps({
                    "versionTitle": version["title"], "actualLanguage": "he", "text": [],
                    "versionTitleInHebrew": (hebrew_titles or {}).get((item["en"], version["title"]))}), encoding="utf-8")
        selection_report.mark_reach({"books": books}, root, root)


def summarize(books, old, new, **changes):
    diff = {"books": {"added": [], "he_renamed": [], "en_renamed": [], "moved": [], **changes}}
    mark_reach(books)
    return selection_report.summarize({"blockers": ["b"], "alerts": ["a"], "books": books}, diff, old, new)


class SummarizeTest(unittest.TestCase):
    def names(self, result, kind):
        return {(i.get("title") or i["en"], i["decision"], i["new"]) for i in result[kind]}

    def test_a_registered_book_and_its_registered_editions_are_not_news(self):
        manifest = {path("Old"): "1", path("Old", "A"): "2"}
        result = summarize([book("Old", "allow", True, [edition("A", "allow", True)])], manifest, manifest)
        self.assertEqual({"blockers": ["b"], "alerts": ["a"], "books": [], "editions": []}, result)

    def test_new_is_what_arrived_or_changed_its_name_since_the_previous_release(self):
        books = [book(en, "undecided") for en in ("Added", "Renamed", "New Name", "Moved", "Waiting")]
        result = summarize(books, {}, {}, added=[{"en": "Added"}], he_renamed=[{"en": "Renamed"}],
                           en_renamed=[{"old_en": "Old Name", "new_en": "New Name"}], moved=[{"en": "Moved"}])
        self.assertEqual({("Added", "undecided", True), ("Renamed", "undecided", True), ("New Name", "undecided", True),
                          ("Moved", "undecided", True), ("Waiting", "undecided", False)}, self.names(result, "books"))

    def test_a_rejected_book_is_told_once_unless_the_library_holds_it(self):
        books = [book("Fresh", "reject"), book("Known", "reject"), book("Held", "reject", True)]
        result = summarize(books, {}, {}, added=[{"en": "Fresh"}])
        self.assertEqual({("Fresh", "reject", True), ("Held", "reject", False)}, self.names(result, "books"))

    def test_a_book_of_the_library_that_needs_a_decision_again_is_listed(self):
        result = summarize([book("Old", "undecided", True, [edition("A", "allow", True)])], {}, {})
        self.assertEqual({("Old", "undecided", False)}, self.names(result, "books"))
        self.assertEqual([], result["editions"])

    def test_an_edition_without_a_language_is_held_also_in_a_book_that_enters_now(self):
        unknown = edition("A", "undecided", language=None)
        for registered in (True, False):
            result = summarize([book("X", "allow", registered, [unknown, edition("B", "undecided")])], {}, {})
            held = {e["title"]: e["held"] for e in result["editions"]}
            self.assertEqual({"A": True, "B": False} if registered else {"A": True}, held)

    def test_editions_of_a_book_that_is_not_in_the_library_follow_it(self):
        result = summarize([book("New", "undecided", editions=[edition("A", "undecided")])], {}, {},
                           added=[{"en": "New"}])
        self.assertEqual([], result["editions"])

    def test_new_editions_of_a_book_in_the_library(self):
        old = {path("Old"): "1", path("Old", "A"): "2", path("Old", "Waiting"): "3"}
        new = {**old, path("Old", "B"): "4", path("Old", "C"): "5", path("Old", "Yid"): "6"}
        result = summarize([book("Old", "allow", True, [
            edition("A", "allow", True), edition("B", "undecided"), edition("C", "reject"),
            edition("Waiting", "undecided"), edition("Yid", "reject", language="yi")])], old, new)
        self.assertEqual({("B", "undecided", True), ("C", "reject", True), ("Waiting", "undecided", False)},
                         self.names(result, "editions"))

    def test_an_edition_of_the_library_that_sefaria_now_calls_foreign_is_told_that_it_leaves(self):
        old = {path("Old"): "1", path("Old", "A"): "2"}
        result = summarize([book("Old", "allow", True, [edition("A", "reject", True, language="yi")])], old, old)
        self.assertEqual({("A", "reject", False)}, self.names(result, "editions"))
        self.assertTrue(result["editions"][0]["registered"])

    def test_an_edition_without_a_file_is_new_when_the_text_changed(self):
        editions = [edition("Merged only", "undecided", file="", language=None)]
        for text, new in (("1", False), ("2", True)):
            result = summarize([book("Old", "allow", True, editions)], {path("Old"): "1"}, {path("Old"): text})
            self.assertEqual({("Merged only", "undecided", new)}, self.names(result, "editions"))


class ReachTest(unittest.TestCase):
    """Where a pasted line would touch something besides the item it is offered for."""

    def authors(self, *people, **lists):
        """[(shared, library books)] of the authors of one waiting book beside a library of `people`."""
        waiting = book("New", "undecided", authors=people[:1])
        library = [book(f"Old {i}", "allow", True, authors=[a]) for i, a in enumerate(people[1:])]
        mark_reach([waiting, *library], **lists)
        return [(a["shared"], a["library_books"]) for a in waiting["authors"]]

    def test_the_library_books_of_an_author_are_counted(self):
        cohen = lambda: author("יוסף כהן", "a")
        self.assertEqual([(False, 2)], self.authors(cohen(), cohen(), cohen(), author("אחר", "o")))

    def test_a_name_that_is_not_theirs_alone(self):
        self.assertEqual([(True, 0)], self.authors(author("יוסף כהן", "a"), author("יוֹסֵף  כהן", "b")))
        self.assertEqual([(True, 0)], self.authors(author("יוסף כהן", "a"), approved_authors=["יוסף כהן | b"]))
        self.assertEqual([(False, 0)], self.authors(author("יוסף כהן", "a"), approved_authors=["אחר | b"]))
        self.assertEqual([(False, 0)], self.authors(author("יוסף כהן", "a", "allow"), approved_authors=["יוסף כהן | a"]))

    def test_every_line_that_approves_a_book_by_name_is_found(self):
        books = [book("A", "undecided"), book("B", "undecided"), book("C", "undecided")]
        mark_reach(books, approved_books=["A he", "b", 'a "HE"', "a"])
        self.assertEqual([["a", "A he", 'a "HE"'], ["b"], []], [b["approvals"] for b in books])

    def test_a_hebrew_title_of_two_books_gives_the_english_one(self):
        books = [book("A", "undecided"), book("B", "allow", True), book("C", "undecided"), book("d he", "allow", True)]
        books[1]["he"] = books[0]["he"]
        books.append(book("D", "undecided"))
        mark_reach(books)
        self.assertEqual({"A": "A", "C": "C he", "D": "D"}, {b["en"]: b["line"] for b in books if not b["registered"]})

    def test_an_edition_named_as_the_hebrew_name_of_one_in_the_library(self):
        books = lambda: [book("X", "allow", True, [edition("וילנא", "undecided"), edition("Other", "undecided"),
                                                   edition("Vilna", "allow", True)])]
        for hebrew, shared in (('וילנ"א', True), (None, False)):
            marked = books()
            mark_reach(marked, hebrew_titles={("X", "Vilna"): hebrew})
            self.assertEqual([shared, False], [e["shared"] for e in marked[0]["editions"][:2]])


ENGINE = """
import json, os, pathlib, sys
option = lambda name: pathlib.Path(sys.argv[sys.argv.index(name) + 1])
def tries(action):
    try:
        action()
        return True
    except OSError:
        return False
def connect():
    import socket
    socket.create_connection(("1.1.1.1", 53), timeout=5).close()
seen = {
    "export": sorted(p.name for p in option("--export").iterdir()),
    "books": option("--otzaria-books").read_text(encoding="utf-8").splitlines(),
    "authors": option("--author-changes").read_text(encoding="utf-8"),
    "token": os.environ.get("GH_TOKEN"),
    "network": tries(connect),
    "writes": [str(p) for p in (option("--export"), pathlib.Path(__file__).parent, option("--otzaria-books").parent)
               if tries((p / "written").touch)],
}
waiting = {"path": "json/x/New/merged.json", "en": "New", "he": "חדש", "category": "", "rule": "", "held": True,
           "authors": [], "registered": False, "decision": "undecided", "text_from": None, "editions": []}
option("--out").write_text(json.dumps(
    {"format": 1, "blockers": [], "alerts": [json.dumps(seen)], "books": [waiting]}))
"""
BROKEN = "print('::error::books_whitelist.txt: the file is empty'); raise SystemExit(2)"


def commit(directory, files, tag=None):
    """A new commit holding exactly `files`, in a local stand-in for a GitHub repository."""
    git = lambda *a: subprocess.run(["git", "-C", str(directory), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                    check=True, capture_output=True, text=True).stdout.strip()
    for name, text in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(text, encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "x")
    if tag:
        git("tag", tag)
    return git("rev-parse", "HEAD")


class ReportTest(unittest.TestCase):
    TAG = "fordb-sha256-" + "a" * 64

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name, branch in (("seforim", "otzaria"), ("library", "main")):
            subprocess.run(["git", "init", "-q", "-b", branch, str(self.root / name)], check=True)
        commit(self.root / "library", {
            "manual_links_packaging.py": 'BOOK_ROOTS = (\n    "A/ספרים/אוצריא",\n)\n',
            "fordb_latest_pointer.json": json.dumps({"tag": self.TAG}),
            selection_report.AUTHOR_CHANGES: "released",
            "A/ספרים/אוצריא/ש/נארז.txt": "", "A/ספרים/אוצריא/ש/נארז.pdf": "", "A/ספרים/לא נארז.txt": "",
        }, tag=self.TAG)
        # The change is on main, and the ForDB release that would hold it is not out yet.
        self.library = commit(self.root / "library", {selection_report.AUTHOR_CHANGES: "main"})
        for name in ("json", "schemas"):
            (self.root / "exports" / name).mkdir(parents=True)
        for name in ("old.txt", "new.txt"):
            (self.root / name).write_text("", encoding="utf-8")
        (self.root / "machine.json").write_text(json.dumps(
            {"books": {k: [] for k in ("added", "he_renamed", "en_renamed", "moved")}}))
        self.forum = self.root / "forum.json"
        self.forum.write_text('{"new_tag": "t"}')

    def report(self, engine, *extra):
        self.seforim = commit(self.root / "seforim", {
            selection_report.SCRIPT: engine, f"{selection_report.LISTS}/books_whitelist.txt": "חדש"})
        with contextlib.redirect_stdout(io.StringIO()):
            code = selection_report.main([
                str(self.forum), "--machine-json", str(self.root / "machine.json"),
                "--old-manifest", str(self.root / "old.txt"), "--new-manifest", str(self.root / "new.txt"),
                "--exports-dir", str(self.root / "exports"), "--seforim-library", (self.root / "seforim").as_uri(),
                "--otzaria-library", (self.root / "library").as_uri(), *extra])
        self.assertEqual(0, code)
        written = json.loads(self.forum.read_text(encoding="utf-8"))
        self.assertEqual("t", written["new_tag"])
        return written["selection"]

    def test_the_script_gets_what_the_build_pins(self):
        selection = self.report(ENGINE, "--without-container")
        seen = json.loads(selection["alerts"][0])
        self.assertEqual(["json", "schemas"], seen["export"])
        self.assertEqual(["A/ספרים/אוצריא/ש/נארז.txt"], seen["books"])
        self.assertEqual("released", seen["authors"])
        self.assertEqual({"seforim_library": self.seforim, "otzaria_library": self.library, "fordb": self.TAG},
                         selection["inputs"])
        self.assertEqual(["חדש"], selection["books"][0]["approvals"])  # read from the lists of the same commit

    def test_a_failure_is_told_in_the_post_and_stops_nothing(self):
        refused = self.report(BROKEN, "--without-container")["error"]
        self.assertIn("גם הבנייה תיעצר על כך: books_whitelist.txt: the file is empty", refused)
        # Whatever else stops it, docker for one, says nothing about the build.
        crashed = self.report("import sys; sys.exit('docker: no such image')", "--without-container")["error"]
        self.assertIn("docker: no such image", crashed)
        self.assertNotIn("הבנייה", crashed)
        self.assertIn("error", self.report(ENGINE, "--without-container", "--seforim-library", "file:///nowhere"))

    def test_a_run_that_is_killed_leaves_an_error_and_not_an_undivided_post(self):
        with mock.patch.object(selection_report, "run_selection", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.report(ENGINE)
        self.assertIn("error", json.loads(self.forum.read_text(encoding="utf-8"))["selection"])

    @unittest.skipUnless(os.getenv("SELECTION_CONTAINER_TEST"), "needs docker; tests.yml runs it")
    def test_the_script_has_no_network_no_token_and_writes_only_its_output(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "secret"}):
            selection = self.report(ENGINE)
        self.assertNotIn("error", selection)
        seen = json.loads(selection["alerts"][0])
        self.assertEqual((None, False, []), (seen["token"], seen["network"], seen["writes"]))
        self.assertEqual("released", seen["authors"])


if __name__ == "__main__":
    unittest.main()

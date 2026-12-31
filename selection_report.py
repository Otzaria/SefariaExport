#!/usr/bin/env python3
"""Add SeforimLibrary's decisions about this export to the forum diff, under "selection".

SeforimLibrary imports a Sefaria book or edition only when its lists approve it.  Its own
scripts/sefaria_selection.py decides here too, on the inputs the coming build is going to pin:
the lists and the script at the head of `otzaria`, the books otzaria-library packages at the head
of `main`, and the author names of the released ForDB.  The build pins them some minutes after
the post, so a change made in between can still change a decision; the post links the commits it
used.  post_to_forum.py renders the result, also when an old post is re-published from the
release's forum_changelog_diff.json.

The script comes from another repository's moving branch and this job can publish releases, so it
runs in a container without network, credentials or write access to anything but its output.

The forum never holds back a release: whatever fails here is reported in the post, exit code 0.
"""
import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from generate_changelog import (blacklist_lines, book_records, load_manifest, normalize_title_key,
                                read_version_file, version_records)

SCRIPT = "scripts/sefaria_selection.py"
LISTS = "generator/sefariasqlite/src/jvmMain/resources"
AUTHOR_CHANGES = "ForDB/sefaria_author_changes.csv"
# docker buildx imagetools inspect python:3.12-slim --format '{{json .Manifest.Digest}}'
IMAGE = "python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76"
FETCH_SECONDS = 90  # one git command or the image; each takes a few seconds
ENGINE_SECONDS = 300  # ~20 s


class SelectionFailed(Exception):
    """Shown to the reader of the post, in Hebrew."""


def run(what, *command, seconds=FETCH_SECONDS):
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=seconds)
    except subprocess.TimeoutExpired:
        raise SelectionFailed(f"{what}: לא הסתיים תוך {seconds} שניות") from None
    if done.returncode:
        raise SelectionFailed(f"{what}: {done.stderr.strip()[-300:]}")
    return done.stdout


def git(directory, *arguments):
    return run(f"git {arguments[0]} נכשל", "git", "-C", str(directory), *arguments)


def clone(url, directory, branch):
    """The head of the branch without its files; returns the commit."""
    directory.mkdir()
    git(directory, "clone", "--quiet", "--depth", "1", "--filter=blob:none", "--no-checkout", "--branch", branch, url, ".")
    return git(directory, "rev-parse", "HEAD").strip()


def packaged_books(library):
    """Paths of the .txt files otzaria-library packages, by its own BOOK_ROOTS."""
    source = git(library, "show", "HEAD:manual_links_packaging.py")
    roots = next((ast.literal_eval(node.value) for node in ast.parse(source).body
                  if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "BOOK_ROOTS"), None)
    if not roots:
        raise SelectionFailed("אין BOOK_ROOTS ב־manual_links_packaging.py")
    prefixes = tuple(f"{root}/" for root in roots)
    return [path for path in git(library, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0")
            if path.startswith(prefixes) and path.endswith(".txt")]


def released_author_changes(library):
    """(release tag, the author names in it).  The build reads the released ForDB, which stays
    behind `main` while a ForDB change fails its checks."""
    tag = json.loads(git(library, "show", "HEAD:fordb_latest_pointer.json"))["tag"]
    if not re.fullmatch(r"fordb-sha256-[0-9a-f]{64}", tag):
        raise SelectionFailed(f"מצביע לא תקין ל־ForDB: {tag}")
    git(library, "fetch", "--quiet", "--depth", "1", "--filter=blob:none", "origin", f"refs/tags/{tag}")
    return tag, git(library, "show", f"FETCH_HEAD:{AUTHOR_CHANGES}")


def decide(export, tool, inputs, out, contained):
    """Run SeforimLibrary's script and return its decisions."""
    if contained:
        run("הורדת הקונטיינר נכשלה", "docker", "pull", "--quiet", IMAGE)
        inside = {export: "/export", tool: "/tool", inputs: "/inputs", out: "/out"}
        command = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL",
                   "--security-opt", "no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}"]
        for path, name in inside.items():
            command += ["--volume", f"{path}:{name}" + ("" if path == out else ":ro")]
        command += [IMAGE, "timeout", str(ENGINE_SECONDS), "python3"]
    else:
        inside = {path: path for path in (export, tool, inputs, out)}
        command = [sys.executable]
    command += ["-X", "utf8", f"{inside[tool]}/{SCRIPT}", "decide", "--report-only", "--export", str(inside[export]),
                "--otzaria-books", f"{inside[inputs]}/books.txt", "--author-changes", f"{inside[inputs]}/authors.csv",
                "--out", f"{inside[out]}/selection.json"]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=ENGINE_SECONDS + 30)
    except subprocess.TimeoutExpired:
        done = None
    if done is None or done.returncode == 124:  # `timeout`
        raise SelectionFailed(f"{SCRIPT} לא סיים תוך {ENGINE_SECONDS} שניות")
    print(done.stdout, done.stderr, sep="\n")
    if done.returncode:
        if reasons := re.findall(r"^::error::(.+)$", done.stdout, re.M):  # what the script itself refuses
            raise SelectionFailed("גם הבנייה תיעצר על כך: " + "; ".join(reasons))
        raise SelectionFailed(f"הרצת {SCRIPT} נכשלה (קוד {done.returncode}): {done.stderr.strip()[-300:]}")
    decisions = json.loads((out / "selection.json").read_text(encoding="utf-8"))
    if decisions["format"] != 1:
        raise SelectionFailed(f"{SCRIPT} כתב פורמט לא מוכר: {decisions['format']}")
    return decisions


def author_key(name):
    """As the script reads the name in a list: also without nikud and invisible marks."""
    name = re.sub("[\u0591-\u05BD\u05BF-\u05C7\u200E\u200F\u202A-\u202E\u2066-\u2069\uFEFF]", "", name)
    return normalize_title_key(" ".join(name.replace("\u200B", " ").split()))


def mark_reach(decisions, lists, export):
    """Mark where a line for an item would touch something else, for the post to offer only lines that do not.

    book["line"]: its name in the lists, the English one if the Hebrew one also names another book.
    book["approvals"]: the lines that approve it by name already; a book in both lists stops the build.
    author["shared"]: another author has this name too, and the lists keep one line for a name.
    author["library_books"]: how many books of this author the library holds.
    edition["shared"]: its name is also the Hebrew name of an edition of the book that the library holds.
    """
    approvals, titles, people, books_of = defaultdict(list), Counter(), defaultdict(set), Counter()
    for line in blacklist_lines(lists / "books_whitelist.txt"):
        approvals[normalize_title_key(line)].append(line)
    approved_authors = {author_key(line.partition("|")[0]) for line in blacklist_lines(lists / "authors_whitelist.txt")}
    keys = {book["en"]: {normalize_title_key(book["he"]), normalize_title_key(book["en"])} for book in decisions["books"]}
    for book in decisions["books"]:
        titles.update(keys[book["en"]])
        for author in book["authors"]:
            identity = author["slug"] or author["he"]
            people[author_key(author["he"])].add(identity)
            books_of[identity] += book["registered"] and book["decision"] == "allow"
    for book in decisions["books"]:
        book["line"] = book["he"] if titles[normalize_title_key(book["he"])] == 1 else book["en"]
        book["approvals"] = [line for key in sorted(keys[book["en"]]) for line in approvals.get(key, ())]
        for author in book["authors"]:
            name = author_key(author["he"])
            author["shared"] = len(people[name]) > 1 or author["decision"] == "undecided" and name in approved_authors
            author["library_books"] = books_of[author["slug"] or author["he"]]
        waiting = [e for e in book["editions"] if e["decision"] == "undecided"]
        held = [e["file"] for e in book["editions"] if e["file"] and e["registered"] and e["decision"] == "allow"]
        hebrew = {normalize_title_key(read_version_file(export, str(Path(book["path"]).with_name(file))).he_title)
                  for file in held} if waiting else set()
        for edition in waiting:
            edition["shared"] = normalize_title_key(edition["title"]) in hebrew


def run_selection(export, seforim_library, otzaria_library, work, contained=True):
    """(decisions, what they were made from)"""
    tool, library, inputs, out = (work / name for name in ("tool", "library", "inputs", "out"))
    lists_commit = clone(seforim_library, tool, "otzaria")
    git(tool, "checkout", "--quiet", "HEAD", "--", SCRIPT, LISTS)
    library_commit = clone(otzaria_library, library, "main")
    fordb, author_changes = released_author_changes(library)
    inputs.mkdir()
    out.mkdir()
    (inputs / "books.txt").write_text("\n".join(packaged_books(library)), encoding="utf-8")
    (inputs / "authors.csv").write_text(author_changes, encoding="utf-8")
    decisions = decide(export, tool, inputs, out, contained)
    mark_reach(decisions, tool / LISTS, export)
    return decisions, {
        "seforim_library": lists_commit, "otzaria_library": library_commit, "fordb": fordb}


def summarize(decisions, diff, old, new):
    """What this export would change in the library, and everything that waits for a decision.

    Whatever waits is listed every week until it is settled, so a week whose post was not sent
    loses nothing.  `new` marks an item that arrived, or changed its name or place, since the
    previous release; the post puts those first.  A rejected item is listed only when it is new,
    or when the library still holds it.
    """
    changed = {b.get("new_en") or b["en"]
               for kind in ("added", "he_renamed", "en_renamed", "moved") for b in diff["books"][kind]}
    old_texts, new_texts = ({en: r["sha"] for en, r in book_records(m).items()} for m in (old, new))
    old_files = {(r["book_en"], r["filename"]) for r in version_records(old).values()}
    books, editions = [], []
    for book in decisions["books"]:
        folder = book["path"].split("/")[-2]
        is_new = folder in changed
        if not (book["registered"] and book["decision"] == "allow"):
            if book["decision"] != "reject" or is_new or book["registered"]:
                books.append({"en": book["en"], "he": book["he"], "category": book["category"],
                              "authors": book["authors"], "decision": book["decision"], "rule": book["rule"],
                              "held": book["held"], "line": book["line"], "approvals": book["approvals"],
                              "registered": book["registered"], "new": is_new})
            if book["decision"] != "allow":
                continue
        for edition in book["editions"]:
            file = edition["file"]
            # The language is checked before the lists, so no line in them settles this edition.
            held = bool(file) and edition["language"] is None and edition["decision"] == "undecided"
            if not (book["registered"] or held):
                continue  # it follows the book
            if edition["registered"] and edition["decision"] == "allow":
                continue
            # A foreign edition is no news, unless the library holds it: then it leaves.
            if edition["language"] not in (None, "he") and not edition["registered"]:
                continue
            # An edition without a file is known only from the main text.
            fresh = is_new or ((folder, file.removesuffix(".json")) not in old_files if file
                               else old_texts.get(folder) != new_texts.get(folder))
            if edition["decision"] != "reject" or fresh or edition["registered"]:
                editions.append({"book_en": book["en"], "book_he": book["he"], "book_line": book["line"],
                                 "title": edition["title"], "shared": edition.get("shared", False),
                                 "decision": edition["decision"], "rule": edition["rule"], "held": held,
                                 "registered": edition["registered"], "new": fresh})
    return {"blockers": decisions["blockers"], "alerts": decisions["alerts"], "books": books, "editions": editions}


def add_selection(path, selection):
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["selection"] = selection
    done = path.with_name(path.name + ".new")
    done.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    done.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("forum_json", type=Path, help="forum_changelog_diff.json, updated in place")
    parser.add_argument("--machine-json", type=Path, required=True, help="the unfiltered changelog_diff.json")
    parser.add_argument("--old-manifest", required=True)
    parser.add_argument("--new-manifest", required=True)
    parser.add_argument("--exports-dir", type=Path, required=True)
    parser.add_argument("--seforim-library", default="https://github.com/Otzaria/SeforimLibrary.git", help="git URL")
    parser.add_argument("--otzaria-library", default="https://github.com/Otzaria/otzaria-library.git", help="git URL")
    parser.add_argument("--without-container", action="store_true",
                        help="run SeforimLibrary's script directly, on a machine that holds no secrets")
    args = parser.parse_args(argv)

    # What the post says if this process is killed, by the step's time limit for example.
    add_selection(args.forum_json, {"error": "החישוב נקטע באמצע"})
    try:
        with tempfile.TemporaryDirectory() as work:
            decisions, inputs = run_selection(args.exports_dir.resolve(), args.seforim_library, args.otzaria_library,
                                              Path(work).resolve(), not args.without_container)
        diff = json.loads(args.machine_json.read_text(encoding="utf-8"))
        selection = {"inputs": inputs,
                     **summarize(decisions, diff, load_manifest(args.old_manifest), load_manifest(args.new_manifest))}
    except Exception as error:  # noqa: BLE001 - reported in the post, never fatal to the release
        reason = str(error) if isinstance(error, SelectionFailed) else f"{type(error).__name__}: {error}"
        print(f"::error::The Sefaria selection could not be computed: {reason}")
        selection = {"error": reason}
    add_selection(args.forum_json, selection)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

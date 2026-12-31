#!/usr/bin/env python3
"""Post the changelog diff to the Otzaria forum as a Hebrew post (gated, non-fatal)."""
import argparse
import json
import os
import time
from collections import Counter, defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Jerusalem")

# The forum enforces a per-user delay between posts (currently 1s), so the
# threads are written one after another with room to spare rather than in a
# tight loop — the tight loop silently lost every second post.
DEFAULT_POST_DELAY_SECONDS = 4.0
DEFAULT_POST_ATTEMPTS = 4

# The forum refuses a post of more than 32767 characters; the footer is added later.
MAX_POST_LENGTH = 32000
# One reason or alert; some of them name every book they are about.
MAX_ITEM_LENGTH = 1500
# Where a pasted line goes: the live lists, which the next build reads when it is dispatched.
LISTS_URL = "https://github.com/Otzaria/SeforimLibrary/edit/otzaria/generator/sefariasqlite/src/jvmMain/resources/"
GUIDE_URL = "https://github.com/Otzaria/SeforimLibrary/blob/otzaria/docs/SEFARIA_SELECTION.md"
EXPORTER_URL = "https://github.com/Otzaria/SefariaExport"
# An edition that arrives in this many books at once is offered as one line for all of them.
SHARED_EDITION_BOOKS = 3


def truthy(val, default=True):
    if val is None:
        return default
    return val.strip().lower() not in ("false", "0", "no", "off", "")


def load_json(path, fallback):
    if path and os.path.isfile(path) and os.path.getsize(path) > 0:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return fallback


def heb_date(day=None):
    """Hebrew date string for `day` (default: today in Israel).

    An explicit day matters when re-publishing a post for an older release:
    the post must carry that release's date, not the day it was resent.
    """
    day = day or datetime.now(tz=TZ).date()
    try:
        from pyluach import dates
        return dates.HebrewDate.from_pydate(day).hebrew_date_string()
    except Exception:
        return day.strftime("%Y-%m-%d")


def he_of(book, key="he"):
    """Hebrew title with an English fallback."""
    return book.get(key) or book.get("en") or book.get("new_en") or ""


def bullets(lines):
    return "\n".join(f"* {x}" for x in lines)


def rename_lines(he_renamed, en_renamed):
    """Old→new name pairs (Hebrew) from both Hebrew-title and English-title renames."""
    pairs = [(b["old_he"], b["new_he"]) for b in he_renamed
             if b.get("old_he") and b.get("new_he")]
    pairs += [(b["old_he"], b["new_he"]) for b in en_renamed
              if b.get("old_he") and b.get("new_he") and b["old_he"] != b["new_he"]]
    return [f"«{old}» שונה ל־«{new}»" for old, new in sorted(set(pairs))]


def move_lines(moved):
    return [f"{he_of(b)} — הועבר מ־{b['old_category']} אל {b['new_category']}"
            for b in moved]


def version_lines(versions):
    """Pasteable `book | versionTitle` lines for new editions (for black_versions.txt)."""
    out = []
    for v in sorted(versions, key=lambda v: (v.get("book_he") or v.get("book_en") or "",
                                             v.get("version") or "")):
        book = v.get("book_he") or v.get("book_en") or ""
        mark = "" if v.get("exact", True) else "  ⁇"
        out.append(f"{book} | {v.get('version', '')}{mark}")
    return out


def unblocked_lines(books):
    """Books blacklisted only under their previous title/path, now importable."""
    out = []
    for b in books:
        if b.get("reason") == "title":
            out.append(f"{he_of(b)} — נחסם בעבר בשם «{b['old_name']}»")
        elif b.get("reason") == "path":
            out.append(f"{he_of(b)} — נחסם בעבר בנתיב «{b['old_name']}»")
        else:
            out.append(f"{he_of(b)} — נתיבו הקודם אינו ידוע, ייתכן שנחסם בעבר")
    return sorted(out)


REST = "הרשימה המלאה בקובץ `forum_changelog_diff.json` של העדכון."

GOLDEN_RATIO = (1 + 5 ** 0.5) / 2


def capped(items, cap, turn=None):
    """(the items to show, a line about the rest).

    With `turn`, the number of the week, the list starts elsewhere every week.  Multiples of the
    golden ratio leave no gap above ~2.7/n after n weeks, so every item gets its turn, also when the
    number that fits changes from post to post."""
    if cap is None or len(items) <= cap:
        return items, ""
    start = int((turn or 0) * GOLDEN_RATIO % 1 * len(items))
    later = "" if turn is None else ", שיופיעו בתורם בהודעות הבאות"
    return (items[start:] + items[:start])[:cap], f"\nועוד {len(items) - cap}{later}; {REST}\n"


def number_of_books(count):
    return "ספר אחד" if count == 1 else f"{count} ספרים"


def clipped(text):
    return text if len(text) <= MAX_ITEM_LENGTH else text[:MAX_ITEM_LENGTH].rsplit(" ", 1)[0] + " …"


def fitted(render, levels):
    """The first of `levels` whose post the forum accepts.

    `render(*level)` returns whole segments, the title first and the least important last.  When
    the shortest level is still too long, segments are left out from the end; none is ever cut in
    the middle, which would break its list or its block of lines to paste.
    """
    for level in levels:
        segments = render(*level)
        if sum(map(len, segments)) <= MAX_POST_LENGTH:
            return "".join(segments)
    note = f"\n**ההודעה קוצרה.** {REST}\n"
    while sum(map(len, segments)) + len(note) > MAX_POST_LENGTH:
        segments.pop()
    return "".join(segments) + note


def list_segments(sections, cap):
    """One segment for each (heading, lines) that has lines."""
    out = []
    for heading, lines in sections:
        if lines:
            shown, rest = capped(lines, cap)
            out.append(f"\n## {heading}:\n{bullets(shown)}\n{rest}")
    return out


PLAIN_LEVELS = ((None,), (300,), (100,), (30,), (10,))


def build_changes_post(diff, date):
    """'שינויים בספרים' post: renames, moves, content updates, removals."""
    books = diff.get("books", {})
    sections = (
        ("שינויי שם (שם קודם ⟶ שם חדש)", rename_lines(books.get("he_renamed", []), books.get("en_renamed", []))),
        ("ספרים שהועברו", sorted(move_lines(books.get("moved", [])))),
        ("עודכנו/תוקנו הספרים הבאים", sorted({he_of(b) for b in books.get("content_changed", [])})),
        ("הוסרו הספרים הבאים", sorted({he_of(b) for b in books.get("removed", [])})),
    )
    title = f"# עדכון ספריית ספריא (Sefaria) — שינויים בספרים\n**עדכון {date}**\n"
    return (fitted(lambda cap: [title, *list_segments(sections, cap)], PLAIN_LEVELS),
            any(lines for _, lines in sections))


def build_new_books_post(diff, date, notice=""):
    """'ספרים חדשים' post: newly added books, books no longer blacklisted, new versions."""
    books = diff.get("books", {})
    sections = (
        ("ספרים חדשים", sorted({he_of(b) for b in books.get("added", [])})),
        ("ספרים שנחסמו בעבר בשם או בנתיב קודם ואינם חסומים עוד", unblocked_lines(books.get("previously_blocked", []))),
    )
    versions = version_lines(diff.get("versions", {}).get("added", []))

    def render(cap):
        segments = [f"# עדכון ספריית ספריא (Sefaria) — ספרים חדשים\n**עדכון {date}**\n{notice}",
                    *list_segments(sections, cap)]
        if versions:
            # Pasteable `book | versionTitle` lines for triage into black_versions.txt.
            shown, rest = capped(versions, cap)
            segments.append(f"\n## גרסאות (מהדורות) חדשות:\n{code_block(shown)}{rest}")
        return segments

    return fitted(render, PLAIN_LEVELS), bool(versions or any(lines for _, lines in sections))


def list_link(name):
    return f"[{name}]({LISTS_URL}{name})"


def code_block(lines):
    return "```\n" + "\n".join(lines) + "\n```\n"


def by_rule(books, editions, cap):
    """One bullet for each rule, with everything it decided."""
    groups = defaultdict(list)
    for book in books:
        leaves = " (יוצא מהספרייה)" if book["registered"] else ""
        groups[book["rule"]].append(f"«{book['he']}»{leaves}")
    books_of = defaultdict(list)
    for edition in editions:
        leaves = " (יוצאת מהספרייה)" if edition["registered"] else ""
        books_of[edition["rule"], edition["title"], leaves].append(edition["book_he"])
    for (rule, title, leaves), titles in books_of.items():
        shown, rest = capped(titles, cap)
        groups[rule].append(f"המהדורה «{title}»{leaves} של {', '.join(shown)}"
                            + (f" ועוד {len(titles) - len(shown)}" if rest else ""))
    lines = []
    for rule, items in sorted(groups.items()):
        shown, rest = capped(sorted(items), cap)
        lines.append(f"**{rule}**: {', '.join(shown)}" + (f" ועוד {len(items) - len(shown)}" if rest else ""))
    return bullets(lines) + "\n"


def undecided_books(heading, books, cap, turn):
    """Books that wait, with the lines that would settle them.  A line that blocks is offered only
    for the book itself: blocking an author also takes out the books the library already holds."""
    parts = [f"\n### {heading} ({len(books)})\n"]
    shown, rest = capped(books, cap, turn)
    lines = []
    for book in shown:
        authors = ", ".join(a["he"] for a in book["authors"]) or "ללא מחבר"
        lines.append(f"**{book['he']}** ({book['en']}): {authors}. {book['category']}. _{book['rule']}_")
    parts.append(bullets(lines) + "\n" + rest)
    white, black = list_link("books_whitelist.txt"), list_link("books_blacklist.txt")
    offered = [b for b in shown if not b["held"] and not b["approvals"]]
    if offered:
        parts.append(f"\nלאשר ספר: להדביק את השורה שלו ב־{white}. לחסום: ב־{black}.\n"
                     + code_block(b["line"] for b in offered))
    held = [b["line"] for b in shown if b["held"] and not b["approvals"]]
    if held:
        parts.append("\nלספרים הבאים אישור לא יעזור עד שהסיבה שלצדם תטופל. לחסום, כדי שלא יופיעו שוב: "
                     f"ב־{black}.\n" + code_block(held))
    approved = [b for b in shown if b["approvals"]]
    if approved:
        parts.append("\nהספרים הבאים כבר אושרו בשמם, ולא ייכנסו עד שהסיבה שלצדם תטופל. כדי לחסום אותם, קודם "
                     f"**למחוק** מ־{white} את כל השורות האלה, כי ספר שנמצא בשתי הרשימות עוצר את הבנייה:\n"
                     + code_block(line for b in approved for line in b["approvals"])
                     + f"ורק אז להוסיף ל־{black}:\n" + code_block(b["line"] for b in approved))
    undecided = {(a["he"], a["slug"]): a for b in offered for a in b["authors"] if a["decision"] == "undecided"}
    authors = {f"{he} | {slug}" if slug else he: a for (he, slug), a in undecided.items() if not a["shared"]}
    if authors:
        parts.append(f"\nלאשר מחבר, עם כל ספריו מעכשיו: ב־{list_link('authors_whitelist.txt')}.\n" + code_block(authors))
    shared = sorted({he for (he, _), a in undecided.items() if a["shared"]})
    if shared:
        parts.append(f"\nאין כאן שורת אישור למחבר {', '.join(f'«{he}»' for he in shared)}: השם שייך ליותר ממחבר אחד, "
                     "או שכבר יש שורה בשם הזה, ושורה נוספת הייתה פוגעת בה. לאשר לפי ספר.\n")
    if undecided:
        present = {he: a["library_books"] for (he, _), a in undecided.items() if a["library_books"]}
        parts.append(f"\n⚠️ חסימת מחבר, ב־{list_link('authors_blacklist.txt')}, מוציאה **גם את ספריו שכבר בספרייה**, "
                     "ולכן אין לה כאן שורה מוכנה."
                     + (" כבר יש בספרייה ספרים של " + ", ".join(f"«{he}» ({number_of_books(n)})" for he, n in present.items())
                        + "." if present else "") + "\n")
    return "".join(parts)


def undecided_editions(heading, editions, cap, turn):
    parts = [f"\n### {heading} ({len(editions)})\n"]
    count = Counter(e["title"] for e in editions)
    series = sorted(t for t, n in count.items() if n >= SHARED_EDITION_BOOKS and "|" not in t)
    white, black = list_link("white_versions.txt"), list_link("black_versions.txt")
    if series:
        shown, rest = capped(series, cap, turn)
        parts.append(f"\nלאשר בשורה אחת בכל הספרים, גם בספרים הבאים ({', '.join(f'«{t}»: {count[t]} ספרים' for t in shown)}): "
                     f"ב־{white}.\n" + code_block(shown) + rest
                     + f"\n⚠️ חסימת מהדורה בכל הספרים, ב־{black}, מוציאה אותה **גם מספרים שכבר בספרייה**, ולכן אין לה "
                       "כאן שורה מוכנה.\n")
    shown, rest = capped(editions, cap, turn)
    lines = [f"{e['book_line']} | {e['title']}" for e in shown if not e["shared"]]
    if lines:
        parts.append(f"\n{'או ספר־ספר. ' if series else ''}לאשר: ב־{white}. לחסום: ב־{black}.\n" + code_block(lines))
    shared = [f"«{e['book_he']}»: {e['title']}" for e in shown if e["shared"]]
    if shared:
        parts.append("\nלמהדורות הבאות אין כאן שורה: השם שלהן הוא גם השם העברי של מהדורה אחרת של אותו ספר, שכבר "
                     f"בספרייה, ושורת חסימה הייתה מוציאה את שתיהן.\n{bullets(shared)}\n")
    return "".join(parts) + rest


def unreadable_editions(editions, cap):
    """The importer refuses to guess their language, whatever the lists say."""
    shown, rest = capped([f"«{e['book_he']}»: {e['title']}" for e in editions], cap)
    return (f"\n### מהדורות שהייצוא שלהן פגום ({len(editions)})\n"
            "אין בקובץ שלהן `actualLanguage`. **שורת אישור או חסימה לא תשחרר את הבנייה**; צריך לתקן את הייצוא "
            f"ב־[SefariaExport]({EXPORTER_URL}) ולהריץ אותו שוב.\n{bullets(shown)}\n{rest}")


def build_selection_post(diff, date, turn, resent=False):
    """'ספרים חדשים' post once SeforimLibrary approves books one by one: what waits for a decision,
    what enters and what stays out by a rule.  `turn`: the number of the week, see capped().
    `resent`: published again for an older release, whose build is long past."""
    selection = diff["selection"]
    of = lambda kind, decision: sorted((item for item in selection[kind] if item["decision"] == decision),
                                       key=lambda item: (item.get("he") or item["book_he"], item.get("title", "")))
    books = of("books", "undecided")
    unreadable = [e for e in of("editions", "undecided") if e["held"]]
    editions = [e for e in of("editions", "undecided") if not e["held"]]
    # Whatever waits returns every week with its lines: a post that failed or was cut loses nothing.
    new_books, old_books = [b for b in books if b["new"]], [b for b in books if not b["new"]]
    new_editions, old_editions = [e for e in editions if e["new"]], [e for e in editions if not e["new"]]
    # Whatever enters is listed until the library holds it; a removal, until the library lost it.
    entering = of("books", "allow"), of("editions", "allow")
    staying = of("books", "reject"), of("editions", "reject")
    blockers, alerts = ([clipped(text) for text in selection[kind]] for kind in ("blockers", "alerts"))
    source = lambda repository, name: f"https://github.com/Otzaria/{repository}/tree/{selection['inputs'][name]}"

    def render(new_cap, old_cap, info_cap):
        segments = [f"# עדכון ספריית ספריא (Sefaria) — ספרים חדשים\n**עדכון {date}**\n"]
        if blockers:
            shown, rest = capped(blockers, new_cap)
            segments.append(f"\n## ⛔ הבנייה תיעצר עד להכרעה\n{bullets(shown)}\n{rest}")
        if unreadable:
            segments.append(unreadable_editions(unreadable, new_cap))
        when = ("שורה שתיכנס עכשיו לענף `otzaria` תיכלל בבנייה הבאה שתופעל." if resent else
                "שורה שתיכנס לענף `otzaria` לפני שהבנייה מופעלת, בדרך כלל כחצי שעה אחרי ההודעה הזו, תיכלל כבר בבנייה "
                "הזו. מאוחר יותר: בבנייה הבאה.")
        waiting = ("מה שכאן **לא ייכנס** לספרייה עד שתתווסף לו שורה, ומופיע בכל הודעה עד שיוכרע. "
                   f"{when} [המדריך]({GUIDE_URL})\n")
        segments.append("\n## צריך להחליט\n" + (waiting if books or editions else "אין מה להכריע.\n"))
        for heading, items, segment, cap in (
            ("ספרים חדשים", new_books, undecided_books, new_cap),
            ("מהדורות חדשות של ספרים שכבר בספרייה", new_editions, undecided_editions, new_cap),
            ("ספרים שממתינים משבועות קודמים", old_books, undecided_books, old_cap),
            ("מהדורות שממתינות משבועות קודמים", old_editions, undecided_editions, old_cap),
        ):
            if items:
                segments.append(segment(heading, items, cap, turn))
        if any(entering):
            segments.append(f"\n## נכנסים, ואין צורך לאשר\n{by_rule(*entering, info_cap)}")
        if any(staying):
            segments.append(f"\n## נשארים בחוץ, ואין צורך לפסול\n{by_rule(*staying, info_cap)}")
        if alerts:
            shown, rest = capped(alerts, info_cap)
            segments.append(f"\n## לתשומת לב\n{bullets(shown)}\n{rest}")
        since = ("ביום הייצוא. ההודעה נשלחת שוב, וייתכן שחלק ממה שבה כבר הוכרע." if resent else
                 "בשעת ההודעה. שינוי בהם לפני הבנייה עשוי לשנות הכרעה.")
        segments.append(f"\nלפי [הרשימות]({source('SeforimLibrary', 'seforim_library')}) ו[ספרי אוצריא]"
                        f"({source('otzaria-library', 'otzaria_library')}) {since}\n")
        return segments

    # What needs no decision is cut first, then what was already announced.
    levels = ((None, None, None), (None, None, 25), (None, None, 5), (None, 100, 5), (None, 50, 5), (None, 25, 3), (100, 10, 3),
              (40, 5, 3), (10, 3, 1), (3, 1, 1))
    return fitted(render, levels), bool(blockers or alerts or books or editions or any(entering) or any(staying))


def build_new_books_thread_post(diff, date, turn=0, resent=False):
    selection = diff.get("selection")
    if selection is None:
        return build_new_books_post(diff, date)
    if "error" not in selection:
        return build_selection_post(diff, date, turn, resent)
    notice = ("\n## ⛔ אין כאן חלוקה למה שנכנס ולמה שמחכה להכרעה\n"
              f"{clipped(selection['error'])}\n\nספר או מהדורה חדשים שלא אושרו אינם נכנסים לספרייה. מה שמחכה להכרעה "
              "יופיע, עם שורות להדבקה, בהודעה הבאה שהחישוב שלה יצליח.\n")
    return build_new_books_post(diff, date, notice)[0], True


def positive_number(name, default):
    """A positive float from env var `name`, or `default` if unset/unusable."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        print(f"⚠️  {name}={raw!r} is not a number — using {default}.")
        return default
    if value <= 0:
        print(f"⚠️  {name}={raw!r} is not positive — using {default}.")
        return default
    return value


def send_posts(client, posts, delay=None, attempts=None):
    """Send every post, spaced out; return the labels that never landed.

    Two rules earn their keep here:

      * posts are spaced by `delay`, and a refusal that names the forum's
        post-rate window is retried with a growing backoff.  Without this the
        second post of the run is rejected every single time.
      * a transport error is NOT retried.  The post may well have been created
        before the connection broke, and a blind retry would duplicate it in
        the thread — a duplicate is worse than a reported miss.
    """
    from otzaria_forum import ForumPostError

    delay = delay if delay is not None else positive_number(
        "FORUM_POST_DELAY_SECONDS", DEFAULT_POST_DELAY_SECONDS)
    attempts = int(attempts if attempts is not None else positive_number(
        "FORUM_POST_ATTEMPTS", DEFAULT_POST_ATTEMPTS))
    failed = []

    for index, (label, topic_id, text) in enumerate(posts):
        if index:
            time.sleep(delay)
        wait = delay
        for attempt in range(1, attempts + 1):
            try:
                resp = client.send_post(text, topic_id)
            except ForumPostError as exc:
                if exc.retryable and attempt < attempts:
                    print(f"⏳ Forum post-rate refusal for {label} (topic {topic_id}), "
                          f"attempt {attempt}/{attempts}: {exc.message} — "
                          f"retrying in {wait:g}s", flush=True)
                    time.sleep(wait)
                    wait *= 2
                    continue
                print(f"❌ Forum post NOT created for {label} (topic {topic_id}) "
                      f"after {attempt} attempt(s): {exc}")
                failed.append(label)
                break
            except Exception as exc:  # transport, or anything else unexpected
                print(f"❌ Forum post for {label} (topic {topic_id}) failed with an "
                      f"undetermined outcome and was NOT retried "
                      f"(it may or may not exist): {exc!r}")
                failed.append(label)
                break
            url = (resp.get("response") or {}).get("url") or ""
            print(f"✅ Posted to forum topic {topic_id} ({label}) {url}".rstrip())
            break

    return failed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("diff_json")
    ap.add_argument("--titles", default="", help="current release titles.json (unused; kept for compat)")
    ap.add_argument("--prev-titles", default="", help="previous release titles.json (unused; kept for compat)")
    ap.add_argument("--topic", type=int, default=int(os.getenv("FORUM_TOPIC_ID", "1617")),
                    help="topic id for the 'changes to existing books' thread")
    ap.add_argument("--new-books-topic", type=int,
                    default=int(os.getenv("FORUM_NEW_BOOKS_TOPIC_ID", "1994")),
                    help="topic id for the 'new books' thread")
    ap.add_argument("--tag", default="")
    ap.add_argument("--only", choices=("both", "changes", "new-books"), default="both",
                    help="which thread(s) to write; 'new-books' re-publishes only that post")
    ap.add_argument("--as-of", dest="as_of", default="",
                    help="YYYY-MM-DD to date the post by (default today); use the original "
                         "release date when re-publishing a post that never landed")
    args = ap.parse_args()

    if args.as_of:
        day = datetime.strptime(args.as_of, "%Y-%m-%d").date()
    else:
        day = datetime.now(tz=TZ).date()

    diff = load_json(args.diff_json, None)
    if not diff:
        print(f"⏭️  No diff file at {args.diff_json} — skipping.")
        return 0
    if not diff.get("has_baseline"):
        print("⏭️  Initial release (no baseline) — skipping forum post.")
        return 0

    date = heb_date(day)
    tag = args.tag or diff.get("new_tag", "")

    changes_text, has_changes = build_changes_post(diff, date)
    new_books_text, has_new_books = build_new_books_thread_post(
        diff, date, turn=day.toordinal() // 7, resent=bool(args.as_of))

    if not (has_changes or has_new_books):
        print("⏭️  No book changes — skipping forum post.")
        return 0

    repo = os.getenv("GITHUB_REPOSITORY")
    footer = f"\n[להורדת העדכון](https://github.com/{repo}/releases/tag/{tag})\n" if (repo and tag) else ""

    posts = []
    if args.only in ("both", "changes") and has_changes:
        posts.append(("שינויים בספרים", args.topic, changes_text + footer))
    if args.only in ("both", "new-books") and has_new_books:
        posts.append(("ספרים חדשים", args.new_books_topic, new_books_text + footer))

    # A re-publish asks for one specific thread; writing "nothing new" into it
    # would add noise to the very thread the miss was reported against.
    if args.only == "new-books" and not has_new_books:
        print("⏭️  Nothing new in this diff — not writing to the new-books thread.")
        return 0
    if args.only == "changes" and not has_changes:
        print("⏭️  No changes in this diff — not writing to the changes thread.")
        return 0

    for label, topic_id, text in posts:
        print(f"----- forum post ({label}, topic {topic_id}) -----")
        print(text)
        print("----------------------")

    # Content is always printed above; only the send is gated.
    if not truthy(os.getenv("POST_TO_FORUM")):
        print("⏭️  POST_TO_FORUM disabled — not sending (dry run).")
        return 0
    username = os.getenv("USER_NAME")
    password = os.getenv("PASSWORD")
    if not username or not password:
        print("⏭️  USER_NAME / PASSWORD not set — not sending.")
        return 0

    from otzaria_forum import OtzariaForumClient
    client = OtzariaForumClient(username.strip().replace(" ", "+"), password.strip())
    try:
        client.login()
        failed = send_posts(client, posts)
    finally:
        try:
            client.logout()
        except Exception:
            pass

    if failed:
        # The step is `continue-on-error`, so this never blocks a release — but
        # a lost post now shows up red instead of hiding behind a ✅.
        print(f"❌ {len(failed)} of {len(posts)} forum post(s) never landed: "
              f"{', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

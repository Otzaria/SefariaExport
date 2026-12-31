"""Tests for the forum publishing path.

The bug these pin down: the two changelog posts were sent in a tight loop, the
forum refused the second one ("ניתן לפרסם פוסט רק פעם ב-1 שניות"), and the
script printed "✅ Posted" for that refusal — so every "new books" post was
lost silently for eleven consecutive releases.
"""
import contextlib
import http.server
import io
import json
import sys
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import otzaria_forum
import post_to_forum
from otzaria_forum import ForumPostError

RATE_LIMIT_MESSAGE = "ניתן לפרסם פוסט רק פעם ב-1 שניות - אנא המתינו לפני פרסום נוסף"


def ok(pid=1, url="https://otzaria.org/forum/post/1"):
    return {"status": {"code": "ok", "message": "OK"}, "response": {"pid": pid, "url": url}}


class FakeClient:
    """Replays a scripted sequence of outcomes per send_post call."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def send_post(self, content, topic_id, to_pid=None):
        self.calls.append((topic_id, content))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class SendPostsTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(post_to_forum.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)
        # send_posts narrates every refusal with ❌ and every retry with ⏳.
        # Left loose, those 19 lines land in the release job's "Validate release
        # tooling" step, so anyone grepping the weekly log for ❌ hits a false
        # positive on a passing test suite (audit of run 33987734987, §4).
        # Captured, not silenced: the assertions below read the buffer.
        self.stdout = io.StringIO()
        redirect = contextlib.redirect_stdout(self.stdout)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def output(self):
        return self.stdout.getvalue()

    def test_every_post_lands_when_the_forum_accepts(self):
        client = FakeClient([ok(1), ok(2)])
        failed = post_to_forum.send_posts(
            client, [("a", 1617, "x"), ("b", 1994, "y")], delay=1, attempts=3)
        self.assertEqual([], failed)
        self.assertEqual([1617, 1994], [topic for topic, _ in client.calls])

    def test_posts_are_spaced_so_the_second_is_not_refused(self):
        client = FakeClient([ok(1), ok(2)])
        post_to_forum.send_posts(
            client, [("a", 1617, "x"), ("b", 1994, "y")], delay=7, attempts=3)
        # Exactly one gap, before the second post and never before the first.
        self.assertEqual([mock.call(7)], self.sleep.call_args_list)

    def test_rate_limited_post_is_retried_until_it_lands(self):
        client = FakeClient([
            ok(1),
            ForumPostError("bad-request", RATE_LIMIT_MESSAGE),
            ok(2),
        ])
        failed = post_to_forum.send_posts(
            client, [("a", 1617, "x"), ("b", 1994, "y")], delay=1, attempts=3)
        self.assertEqual([], failed)
        self.assertEqual(3, len(client.calls))
        self.assertEqual(1994, client.calls[-1][0])
        self.assertIn("⏳", self.output())
        self.assertNotIn("❌", self.output())

    def test_backoff_grows_between_retries(self):
        client = FakeClient([
            ForumPostError("bad-request", RATE_LIMIT_MESSAGE),
            ForumPostError("bad-request", RATE_LIMIT_MESSAGE),
            ok(1),
        ])
        post_to_forum.send_posts(client, [("a", 1994, "x")], delay=2, attempts=4)
        self.assertEqual([mock.call(2), mock.call(4)], self.sleep.call_args_list)

    def test_persistent_refusal_is_reported_as_a_failure(self):
        client = FakeClient([ForumPostError("bad-request", RATE_LIMIT_MESSAGE)] * 3)
        failed = post_to_forum.send_posts(
            client, [("ספרים חדשים", 1994, "x")], delay=1, attempts=3)
        self.assertEqual(["ספרים חדשים"], failed)
        self.assertEqual(3, len(client.calls))
        self.assertIn("❌ Forum post NOT created for ספרים חדשים", self.output())

    def test_non_rate_limit_refusal_is_not_retried(self):
        client = FakeClient([ForumPostError("forbidden", "no-privileges")])
        failed = post_to_forum.send_posts(client, [("a", 1994, "x")], delay=1, attempts=4)
        self.assertEqual(["a"], failed)
        self.assertEqual(1, len(client.calls), "a permanent refusal must not be retried")

    def test_transport_error_is_never_retried(self):
        """The post may already exist; a retry would duplicate it in the thread."""
        client = FakeClient([OSError("connection reset")])
        failed = post_to_forum.send_posts(client, [("a", 1994, "x")], delay=1, attempts=4)
        self.assertEqual(["a"], failed)
        self.assertEqual(1, len(client.calls))
        self.assertIn("undetermined outcome", self.output())

    def test_every_line_this_class_prints_stays_out_of_the_ci_log(self):
        """The capture above is the fix; this is what proves it still holds."""
        self.assertIs(sys.stdout, self.stdout, "setUp must own stdout for every test here")
        client = FakeClient([ok(1)])
        post_to_forum.send_posts(client, [("a", 1617, "x")], delay=1, attempts=1)
        self.assertIn("✅ Posted to forum topic 1617", self.output())

    def test_one_failure_does_not_stop_the_remaining_posts(self):
        client = FakeClient([ForumPostError("forbidden", "no"), ok(2)])
        failed = post_to_forum.send_posts(
            client, [("a", 1617, "x"), ("b", 1994, "y")], delay=1, attempts=1)
        self.assertEqual(["a"], failed)
        self.assertEqual([1617, 1994], [topic for topic, _ in client.calls])


class ForumPostErrorTest(unittest.TestCase):
    def test_the_hebrew_rate_limit_message_is_retryable(self):
        self.assertTrue(ForumPostError("bad-request", RATE_LIMIT_MESSAGE).retryable)

    def test_nodebb_error_keys_are_retryable_across_locales(self):
        self.assertTrue(ForumPostError("bad-request", "[[error:too-many-posts, 10]]").retryable)
        self.assertTrue(ForumPostError("bad-request", "[[error:still-posting]]").retryable)

    def test_other_refusals_are_not_retryable(self):
        self.assertFalse(ForumPostError("forbidden", "[[error:no-privileges]]").retryable)
        self.assertFalse(ForumPostError("bad-request", "").retryable)


class SendPostStatusTest(unittest.TestCase):
    """send_post must decide on `status.code`, not on the HTTP transport."""

    def _client(self, response):
        from otzaria_forum import OtzariaForumClient
        client = OtzariaForumClient("u", "p")
        client.csrf_token = "t"
        client.session = mock.Mock()
        client.session.post.return_value = response
        return client

    def test_ok_status_returns_the_payload(self):
        response = mock.Mock(status_code=200)
        response.json.return_value = ok(7)
        self.assertEqual(ok(7), self._client(response).send_post("x", 1994))

    def test_refusal_raises_even_though_a_body_came_back(self):
        response = mock.Mock(status_code=400)
        response.json.return_value = {
            "status": {"code": "bad-request", "message": RATE_LIMIT_MESSAGE},
            "response": {},
        }
        with self.assertRaises(ForumPostError) as caught:
            self._client(response).send_post("x", 1994)
        self.assertEqual("bad-request", caught.exception.code)
        self.assertTrue(caught.exception.retryable)

    def test_non_json_response_raises(self):
        response = mock.Mock(status_code=502, text="<html>bad gateway</html>")
        response.json.side_effect = ValueError("no json")
        with self.assertRaises(ForumPostError) as caught:
            self._client(response).send_post("x", 1994)
        self.assertEqual("http-502", caught.exception.code)
        self.assertFalse(caught.exception.retryable)


class HungForumTest(unittest.TestCase):
    """The release dispatches the next stage only after the forum step, so nothing may wait forever."""

    def test_no_request_waits_forever(self):
        client = otzaria_forum.OtzariaForumClient("u", "p")
        client.session = mock.Mock()
        client.session.get.return_value.text = '<script>{"csrf_token":"t"}</script>'
        client.session.post.return_value = mock.Mock(status_code=200, json=lambda: ok())
        with contextlib.redirect_stdout(io.StringIO()):
            client.login()
            client.send_post("x", 1994)
            client.logout()
        calls = client.session.get.call_args_list + client.session.post.call_args_list
        self.assertEqual(4, len(calls))
        self.assertEqual({otzaria_forum.TIMEOUT}, {call.kwargs.get("timeout") for call in calls})

    def test_the_step_is_bounded_and_leaves_room_for_every_attempt(self):
        attempts, delay = post_to_forum.DEFAULT_POST_ATTEMPTS, post_to_forum.DEFAULT_POST_DELAY_SECONDS
        # The login page, the login, every attempt and the logout, with the growing waits between attempts.
        longest = (3 + attempts) * sum(otzaria_forum.TIMEOUT) + delay * (2 ** (attempts - 1) - 1)
        for name in ("release.yml", "publish-recovery.yml"):
            text = (Path(__file__).parent / ".github/workflows" / name).read_text(encoding="utf-8")
            step = text.split("- name: Announce new books and new versions on the forum\n")[1].split("- name: ")[0]
            minutes = [int(line.split()[1]) for line in step.splitlines() if line.strip().startswith("timeout-minutes:")]
            self.assertEqual([10], minutes, name)
            self.assertLess(longest, minutes[0] * 60)

    def test_a_post_that_was_received_and_never_answered_is_sent_once(self):
        received, release = [], threading.Event()

        class Hung(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(self.rfile.read(int(self.headers["Content-Length"])))
                release.wait(20)

            def log_message(self, *arguments):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hung)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        client = otzaria_forum.OtzariaForumClient("u", "p")
        client.base_url = f"http://127.0.0.1:{server.server_port}"
        client.session.trust_env = False
        with mock.patch.object(otzaria_forum, "TIMEOUT", (5, 0.3)), contextlib.redirect_stdout(io.StringIO()) as out:
            failed = post_to_forum.send_posts(client, [("a", 1994, "x")], delay=0.01, attempts=4)
        self.assertEqual(["a"], failed)
        self.assertEqual(1, len(received))
        self.assertIn("undetermined outcome", out.getvalue())


class PostSelectionTest(unittest.TestCase):
    """`--only` / `--as-of` exist so a lost post can be re-published faithfully."""

    def _diff(self, **books):
        base = {"added": [], "removed": [], "he_renamed": [], "en_renamed": [],
                "moved": [], "content_changed": []}
        base.update(books)
        return {"new_tag": "2026-08-20_18-42-32387557930-1", "old_tag": "prev",
                "has_baseline": True, "books": base, "versions": {"added": []}}

    def _run(self, diff, argv):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "diff.json"
            path.write_text(json.dumps(diff), encoding="utf-8")
            with mock.patch("sys.argv", ["post_to_forum.py", str(path)] + argv), \
                 mock.patch.dict("os.environ", {"POST_TO_FORUM": "false"}, clear=False), \
                 mock.patch("builtins.print") as printed:
                code = post_to_forum.main()
        return code, "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)

    def test_only_new_books_writes_just_that_thread(self):
        diff = self._diff(added=[{"en": "The Koren Shalem Siddur; Ashkenaz",
                                 "he": "סידור קורן השלם; אשכנז"}],
                          content_changed=[{"en": "Genesis", "he": "בראשית"}])
        code, out = self._run(diff, ["--only", "new-books"])
        self.assertEqual(0, code)
        self.assertIn("topic 1994", out)
        self.assertNotIn("topic 1617", out)
        self.assertIn("סידור קורן השלם; אשכנז", out)

    def test_only_new_books_stays_silent_when_there_is_nothing_new(self):
        diff = self._diff(content_changed=[{"en": "Genesis", "he": "בראשית"}])
        code, out = self._run(diff, ["--only", "new-books"])
        self.assertEqual(0, code)
        self.assertIn("Nothing new in this diff", out)

    def test_as_of_dates_the_post_by_the_original_release(self):
        diff = self._diff(added=[{"en": "X", "he": "ספר"}])
        code, out = self._run(diff, ["--only", "new-books", "--as-of", "2026-08-20"])
        self.assertEqual(0, code)
        self.assertIn(post_to_forum.heb_date(date(2026, 8, 20)), out)

    def test_default_still_writes_both_threads(self):
        diff = self._diff(added=[{"en": "X", "he": "ספר"}],
                          content_changed=[{"en": "Genesis", "he": "בראשית"}])
        code, out = self._run(diff, [])
        self.assertEqual(0, code)
        self.assertIn("topic 1617", out)
        self.assertIn("topic 1994", out)

    def test_new_books_thread_is_never_written_without_new_books(self):
        diff = self._diff(content_changed=[{"en": "Genesis", "he": "בראשית"}])
        code, out = self._run(diff, [])
        self.assertEqual(0, code)
        self.assertIn("topic 1617", out)
        self.assertNotIn("topic 1994", out)
        self.assertNotIn("אין ספרים חדשים", out)

    def test_changes_thread_is_never_written_without_changes(self):
        diff = self._diff(added=[{"en": "X", "he": "ספר"}])
        code, out = self._run(diff, [])
        self.assertEqual(0, code)
        self.assertIn("topic 1994", out)
        self.assertNotIn("topic 1617", out)
        self.assertNotIn("אין שינויים", out)

    def test_a_book_no_longer_blacklisted_is_announced_with_its_old_name(self):
        diff = self._diff(previously_blocked=[
            {"en": "Kav HaYashar", "he": "ספר קב הישר", "old_en": "Kav HaYashar",
             "old_he": "קב הישר", "reason": "title", "old_name": "קב הישר"},
            {"en": "Other", "he": "אחר", "old_en": "Other", "old_he": "אחר",
             "reason": "path", "old_name": "מוסר/אחר"}])
        code, out = self._run(diff, ["--only", "new-books"])
        self.assertEqual(0, code)
        self.assertIn("topic 1994", out)
        self.assertIn("ספר קב הישר — נחסם בעבר בשם «קב הישר»", out)
        self.assertIn("אחר — נחסם בעבר בנתיב «מוסר/אחר»", out)

    def test_release_posts_only_the_new_books_thread(self):
        workflow = (Path(__file__).parent / ".github/workflows/release.yml").read_text(encoding="utf-8")
        command = next(line for line in workflow.splitlines() if "python3 post_to_forum.py" in line)
        self.assertIn("--only new-books", command)


class HebrewDateTest(unittest.TestCase):
    def test_an_explicit_day_is_honoured(self):
        self.assertEqual(post_to_forum.heb_date(date(2026, 8, 20)),
                         post_to_forum.heb_date(date(2026, 8, 20)))
        self.assertNotEqual(post_to_forum.heb_date(date(2026, 8, 20)),
                            post_to_forum.heb_date(date(2026, 9, 2)))


def selected(he, decision, new=True, **changes):
    return {"en": f"{he} (en)", "he": he, "category": "הלכה", "authors": [], "decision": decision,
            "rule": f"כלל {decision}", "held": False, "line": he, "approvals": [], "registered": False, "new": new,
            **changes}


def author(he, slug, decision="undecided", shared=False, library_books=0):
    return {"he": he, "slug": slug, "decision": decision, "shared": shared, "library_books": library_books}


def edition(book, title, decision="undecided", new=True, **changes):
    return {"book_en": f"{book} (en)", "book_he": book, "book_line": book, "title": title, "decision": decision,
            "rule": f"כלל {decision}", "held": False, "shared": False, "registered": False, "new": new, **changes}


class SelectionPostTest(unittest.TestCase):
    """The post once SeforimLibrary decides book by book: decide, enters by a rule, stays out by a rule."""

    def post(self, books=(), editions=(), blockers=(), alerts=(), turn=0):
        diff = {"new_tag": "t", "has_baseline": True, "books": {"added": [{"en": "RAW", "he": "גולמי"}]},
                "selection": {"inputs": {"seforim_library": "abc", "otzaria_library": "def", "fordb": "f"},
                              "blockers": list(blockers), "alerts": list(alerts),
                              "books": list(books), "editions": list(editions)}}
        return post_to_forum.build_new_books_thread_post(diff, "היום", turn)

    def blocks(self, text):
        return [b.split("\n```")[0].splitlines() for b in text.split("```\n")[1::2]]

    def section(self, text, heading):
        self.assertIn(f"## {heading}\n", text)
        return text.split(f"## {heading}\n")[1].split("\n## ")[0]

    def test_a_post_that_is_sent_again_does_not_promise_the_build_that_already_ran(self):
        diff = {"new_tag": "t", "has_baseline": True, "books": {"added": []}, "selection": {
            "inputs": {"seforim_library": "abc", "otzaria_library": "def", "fordb": "f"}, "blockers": [], "alerts": [],
            "books": [selected("ממתין", "undecided")], "editions": []}}
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "diff.json"
            file.write_text(json.dumps(diff), encoding="utf-8")
            texts = []
            for arguments in ([], ["--as-of", "2026-12-31"]):
                with mock.patch("sys.argv", ["post_to_forum.py", str(file), "--only", "new-books", *arguments]), \
                     mock.patch.dict("os.environ", {"POST_TO_FORUM": "false"}), \
                     contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(0, post_to_forum.main())
                texts.append(out.getvalue())
        first, again = texts
        for promise in ("כחצי שעה אחרי ההודעה הזו", "בבנייה הזו", "לפני הבנייה עשוי"):
            self.assertIn(promise, first)
            self.assertNotIn(promise, again)
        self.assertIn("תיכלל בבנייה הבאה", again)
        self.assertIn("ההודעה נשלחת שוב", again)
        self.assertNotIn("ההודעה נשלחת שוב", first)

    def test_each_item_is_in_the_group_of_its_decision(self):
        text, content = self.post([selected("ממתין", "undecided"), selected("נכנס", "allow"),
                                   selected("חסום", "reject")])
        self.assertTrue(content)
        decide = self.section(text, "צריך להחליט")
        enters = self.section(text, "נכנסים, ואין צורך לאשר")
        stays = self.section(text, "נשארים בחוץ, ואין צורך לפסול")
        self.assertIn("**ממתין** (ממתין (en)): ללא מחבר. הלכה. _כלל undecided_", decide)
        self.assertIn("**כלל allow**: «נכנס»", enters)
        self.assertIn("**כלל reject**: «חסום»", stays)
        for name, own in (("ממתין", decide), ("«נכנס»", enters), ("«חסום»", stays)):
            self.assertEqual(text.count(name), own.count(name), name)
        self.assertNotIn("גולמי", text)  # the raw diff is not a decision

    def test_the_paste_lines_are_exactly_what_the_lists_read(self):
        authors = [author("פלוני", "ploni"), author("אלמוני", "almoni", "allow", library_books=7)]
        text, _ = self.post([selected('ספר "א"', "undecided", authors=authors)], [edition("ישן", "Ed, 1900")])
        self.assertEqual([['ספר "א"'], ["פלוני | ploni"], ["ישן | Ed, 1900"]], self.blocks(text))
        self.assertNotIn("כבר יש בספרייה ספרים", text)
        for name in ("books_whitelist", "books_blacklist", "authors_whitelist", "authors_blacklist",
                     "white_versions", "black_versions"):
            self.assertIn(f"({post_to_forum.LISTS_URL}{name}.txt)", text)

    def test_a_held_book_gets_its_reason_and_only_a_line_that_blocks(self):
        text, _ = self.post([selected("כפול", "undecided", held=True, rule="יש ספר של אוצריא בשם הזה",
                                      authors=[author("פלוני", "p")])])
        self.assertIn("יש ספר של אוצריא בשם הזה", text)
        self.assertEqual(1, text.count("```\nכפול\n```"))
        self.assertIn("books_blacklist.txt)", text)
        self.assertNotIn("whitelist.txt)", text)

    def test_a_book_that_is_approved_already_is_told_to_remove_every_line_first(self):
        """A book in both lists stops the build, whichever of its names each of them holds."""
        for held in (True, False):
            text, _ = self.post([selected("כפול", "undecided", held=held, approvals=["Double", "כפול"],
                                          authors=[author("פלוני", "p")])])
            self.assertEqual([["Double", "כפול"], ["כפול"]], self.blocks(text))
            self.assertLess(text.index("**למחוק**"), text.index("ורק אז להוסיף ל־[books_blacklist.txt]"))
            self.assertNotIn("לאשר ספר", text)

    def test_no_line_blocks_more_than_the_item_it_is_offered_for(self):
        """Blocking an author, or an edition in all books, takes out what the library already holds."""
        text, _ = self.post([selected("חדש", "undecided", authors=[author("פלוני", "p", library_books=10)]),
                             selected("עוד", "undecided", authors=[author("אלמוני", "a", library_books=1)]),
                             selected("אחר", "undecided", authors=[author("חדש לגמרי", "n")])],
                            [edition(b, "Vilna") for b in "אבג"])
        for paragraph in text.split("\n\n"):
            if "```" in paragraph:
                self.assertNotIn("authors_blacklist.txt", paragraph)
                if "```\nVilna\n" in paragraph:
                    self.assertNotIn("black_versions.txt", paragraph)
        self.assertIn("כבר יש בספרייה ספרים של «פלוני» (10 ספרים), «אלמוני» (ספר אחד).", text)
        self.assertIn("חסימת מהדורה בכל הספרים", text)

    def test_an_edition_whose_name_is_shared_gets_no_line(self):
        text, _ = self.post(editions=[edition("ישן", "וילנא", shared=True), edition("ישן", "Other")])
        self.assertEqual([["ישן | Other"]], self.blocks(text))
        self.assertIn("* «ישן»: וילנא\n", text)

    def test_authors_who_share_a_name_get_no_line(self):
        text, _ = self.post([selected("א", "undecided", authors=[author("יוסף כהן", "a", shared=True, library_books=3)]),
                             selected("ב", "undecided", authors=[author("יוסף כהן", "b", shared=True, library_books=3)])])
        self.assertEqual([["א", "ב"]], self.blocks(text))
        self.assertIn("אין כאן שורת אישור למחבר «יוסף כהן»:", text)
        self.assertNotIn("authors_whitelist.txt", text)

    def test_an_edition_without_a_language_is_sent_to_the_exporter_and_not_to_the_lists(self):
        text, content = self.post(editions=[edition("ישן", "Broken", held=True)], blockers=["«ישן | Broken»: סיבה"])
        self.assertTrue(content)
        self.assertIn("* «ישן»: Broken", self.section(text, "⛔ הבנייה תיעצר עד להכרעה"))
        self.assertIn(f"]({post_to_forum.EXPORTER_URL})", text)
        self.assertNotIn("versions.txt", text)
        self.assertNotIn("```", text)

    def test_an_edition_of_many_books_is_offered_as_one_line(self):
        text, _ = self.post(editions=[edition(b, "Series") for b in "אבג"] + [edition("ד", "Single")])
        self.assertEqual([["Series"], ["א | Series", "ב | Series", "ג | Series", "ד | Single"]], self.blocks(text))

    def test_whatever_waits_returns_every_week_with_its_lines(self):
        """A week whose decisions failed, or whose post was not sent, must not hide what arrived in it."""
        text, content = self.post([selected("ותיק", "undecided", new=False)], [edition("ישן", "Old", new=False)])
        self.assertTrue(content)
        self.assertEqual([["ותיק"], ["ישן | Old"]], self.blocks(text))
        text, _ = self.post([selected("ותיק", "undecided", new=False), selected("חדש", "undecided")])
        self.assertLess(text.index("### ספרים חדשים (1)"), text.index("### ספרים שממתינים משבועות קודמים (1)"))

    def test_what_leaves_the_library_is_marked(self):
        text, _ = self.post([selected("היה", "reject", new=False, registered=True)],
                            [edition("ישן", "Was", "reject", new=False, registered=True)])
        stays = self.section(text, "נשארים בחוץ, ואין צורך לפסול")
        self.assertIn("«היה» (יוצא מהספרייה)", stays)
        self.assertIn("המהדורה «Was» (יוצאת מהספרייה) של ישן", stays)

    def test_a_blocker_comes_first_and_is_enough_for_a_post(self):
        text, content = self.post(blockers=["סיבה"])
        self.assertTrue(content)
        self.assertLess(text.index("סיבה"), text.index("## צריך להחליט"))

    def test_an_alert_is_enough_for_a_post(self):
        """A renamed edition, for one: nothing to decide, and nobody would hear of it otherwise."""
        text, content = self.post(alerts=["ספריא שינתה שם של מהדורה"])
        self.assertTrue(content)
        self.assertIn("ספריא שינתה שם של מהדורה", self.section(text, "לתשומת לב"))
        self.assertFalse(self.post()[1])

    def assert_whole(self, text):
        """Within the limit, and every block of lines to paste is closed and explained."""
        self.assertLessEqual(len(text), post_to_forum.MAX_POST_LENGTH)
        self.assertIn("forum_changelog_diff.json", text)
        self.assertEqual(0, text.count("```") % 2)
        self.assertTrue(text.endswith("\n"))
        self.assertNotRegex(text, r"\n#+ [^\n]*\n*$")  # a heading with nothing under it

    def test_a_huge_update_fits_the_forum_and_cuts_information_before_decisions(self):
        text, _ = self.post([selected(f"נכנס {i}", "allow") for i in range(5000)]
                            + [selected(f"ותיק {i}", "undecided", new=False) for i in range(3000)]
                            + [selected(f"ממתין {i}", "undecided") for i in range(30)])
        self.assert_whole(text)
        self.assertIn("ועוד 4995", text)
        for i in range(30):
            self.assertIn(f"\nממתין {i}\n", text)
        self.assertIn("### ספרים שממתינים משבועות קודמים (3000)", text)

    def weeks_until_all_seen(self, items, post):
        """With as many items as fit each week: titles differ in length, so their number does too."""
        seen, fitted = set(), set()
        for week in range(len(items)):
            text = post(2000 + week)
            self.assert_whole(text)
            self.assertIn("שיופיעו בתורם בהודעות הבאות", text)
            shown = {line for block in self.blocks(text) for line in block}
            fitted.add(len(shown))
            seen |= shown
            if items <= seen:
                return week + 1, fitted
        self.fail(f"{len(items - seen)} items were never shown")

    def test_a_list_that_is_too_long_shows_every_item_in_its_turn(self):
        names = [f"ספר {i:04} " + "א" * (20 if i < 500 else 120) for i in range(1000)]
        waiting = [selected(name, "undecided", new=False) for name in names]
        weeks, fitted = self.weeks_until_all_seen(set(names), lambda turn: self.post(waiting, turn=turn)[0])
        self.assertGreater(len(fitted), 1)
        self.assertLessEqual(weeks, 2.7 * len(names) / min(fitted))
        series = [edition(f"ישן {i:04} {n}", f"Series {i:04} " + "E" * 60, new=False) for i in range(300) for n in "אבג"]
        lines = {e["title"] for e in series} | {f"{e['book_he']} | {e['title']}" for e in series}
        self.weeks_until_all_seen(lines, lambda turn: self.post(editions=series, turn=turn)[0])

    def test_the_turn_reaches_every_item_whatever_the_length_and_the_number_shown(self):
        for length in (2, 3, 10, 97, 100, 256, 1000):
            for cap in (1, 3, 25):
                items, now = list(range(length)), 105_000
                shown = {i for turn in range(now, now + int(2.7 * length / cap) + 2)
                         for i in post_to_forum.capped(items, cap, turn)[0]}
                self.assertEqual(length, len(shown), (length, cap))

    def test_no_length_of_any_kind_cuts_a_segment(self):
        many = range(3000)
        books = [selected(f"ספר {i} " + "א" * 200, d, new=n) for i in many for d, n in
                 (("undecided", True), ("undecided", False), ("allow", True), ("reject", True))]
        editions = [edition(f"ספר {i}", f"{i % 900} " + "E" * 200, new=n) for i in many for n in (True, False)]
        long = ["מילה " * 20000] * 50
        for post in (self.post(books), self.post((), editions), self.post(books, editions, long, long),
                     self.post((), (), long), self.post([selected("א" * 40000, "undecided")])):
            self.assert_whole(post[0])

    def test_the_plain_posts_fit_the_forum_too(self):
        many = [{"en": f"Book {i}", "he": f"ספר מספר {i}", "old_category": "א", "new_category": "ב",
                 "old_he": f"ישן {i}", "new_he": f"חדש {i}", "reason": "title", "old_name": "ש"} for i in range(4000)]
        diff = {"new_tag": "t", "has_baseline": True, "selection": {"error": "הרשת נפלה " * 5000},
                "books": {k: many for k in ("added", "previously_blocked", "he_renamed", "moved", "content_changed",
                                            "removed")},
                "versions": {"added": [{"book_he": b["he"], "version": "V" * 60} for b in many]}}
        text, _ = post_to_forum.build_new_books_thread_post(diff, "היום")
        self.assert_whole(text)
        self.assertLess(text.index("הרשת נפלה"), text.index("## ספרים חדשים"))
        for build in (post_to_forum.build_changes_post, post_to_forum.build_new_books_post):
            text, _ = build(diff, "היום")
            self.assert_whole(text)
            self.assertIn("ועוד ", text)

    def test_a_failed_selection_keeps_the_old_post_and_says_so(self):
        diff = {"new_tag": "t", "has_baseline": True, "selection": {"error": "הרשת נפלה"},
                "books": {"added": [{"en": "X", "he": "ספר"}]}}
        text, content = post_to_forum.build_new_books_thread_post(diff, "היום")
        self.assertTrue(content)
        self.assertIn("ספר", text)
        self.assertIn("הרשת נפלה", text)

    def test_a_diff_without_decisions_gives_the_post_of_before(self):
        diff = {"new_tag": "t", "has_baseline": True, "books": {"added": [{"en": "X", "he": "ספר"}]}}
        self.assertEqual(post_to_forum.build_new_books_post(diff, "היום"),
                         post_to_forum.build_new_books_thread_post(diff, "היום"))


if __name__ == "__main__":
    unittest.main()

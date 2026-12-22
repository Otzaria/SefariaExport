import base64
import email.utils
import hashlib
import importlib.util
import io
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from collections import Counter
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("fetch_textimages", ROOT / "16a_fetch_textimages.py")
fetch_textimages = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_textimages)


def raster_bytes(format: str, color: str = "white") -> bytes:
    output = io.BytesIO()
    with Image.new("RGB", (2, 2), color) as image:
        image.save(output, format=format)
    return output.getvalue()


PNG = raster_bytes("PNG")


def book_fixture(root: Path, *urls: str, filename: str = "merged.json") -> Path:
    book = root / "json" / "Talmud" / "Sukkah" / filename
    book.parent.mkdir(parents=True, exist_ok=True)
    text = [f'<img src="{url}">' for url in urls]
    book.write_text(json.dumps({"text": text}, ensure_ascii=False), encoding="utf-8")
    return book


def image_urls(prefix: str, count: int) -> list[str]:
    return [f"https://textimages.sefaria.org/{prefix}_{i:03}.png" for i in range(count)]


class VirtualClock:
    """Time that passes only when the code under test sleeps."""

    def __init__(self):
        self.now = 0.0
        self._lock = threading.Lock()

    def sleep(self, seconds):
        with self._lock:
            self.now += max(0.0, seconds)

    def monotonic(self):
        return self.now


class UrlScanTest(unittest.TestCase):
    def test_scans_both_hosts_and_deduplicates_across_versions(self):
        first = "https://textimages.sefaria.org/a/b.png"
        second = "https://storage.googleapis.com/textimages.sefaria.org/c d.png"
        with tempfile.TemporaryDirectory() as tmp:
            exports = Path(tmp)
            book_fixture(exports, first, second)
            book_fixture(exports, second, filename="V.JSON")
            (exports / "json" / "directory.json").mkdir()
            self.assertEqual(fetch_textimages.collect_urls(exports / "json"), [second, first])

    def test_cache_name_and_request_encoding_match_the_embedder(self):
        url = "https://textimages.sefaria.org/a b/ש%20a.png"
        self.assertEqual(fetch_textimages.cache_name(url), hashlib.sha256(url.encode()).hexdigest())
        self.assertEqual(
            fetch_textimages.encode_for_request(url),
            "https://textimages.sefaria.org/a%20b/%D7%A9%20a.png",
        )


class BundleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.exports = Path(tmp.name)

    def test_stores_bytes_and_sidecar_under_the_hash_of_the_url(self):
        url = "https://textimages.sefaria.org/ok.png"
        book_fixture(self.exports, url)
        report = fetch_textimages.run(self.exports, fetch=lambda _url: PNG)
        path = self.exports / "textimages" / fetch_textimages.cache_name(url)
        self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(path.with_suffix(".url").read_bytes(), url.encode())
        self.assertEqual(report, {"attempted": 1, "stored": 1, "failures": []})

    def test_reports_placeholder_html_and_definitive_http_errors(self):
        placeholder_url = "https://textimages.sefaria.org/p.png"
        html_url = "https://textimages.sefaria.org/h.png"
        missing_url = "https://textimages.sefaria.org/m.png"
        book_fixture(self.exports, placeholder_url, html_url, missing_url)
        placeholder = raster_bytes("PNG", "gray")

        def fetch(url):
            if url == placeholder_url:
                return placeholder
            if url == html_url:
                return b"\xef\xbb\xbf<!DOCTYPE html><html>blocked</html>"
            raise fetch_textimages.FinalError("http 404")

        with patch.object(fetch_textimages, "FILTER_PLACEHOLDER_SHA256", {hashlib.sha256(placeholder).hexdigest()}):
            report = fetch_textimages.run(self.exports, fetch=fetch)
        self.assertEqual(report["stored"], 0)
        self.assertEqual(
            {failure["url"]: failure["reason"] for failure in report["failures"]},
            {placeholder_url: "content-filter-placeholder", html_url: "html-instead-of-image", missing_url: "http 404"},
        )
        self.assertEqual(list((self.exports / "textimages").iterdir()), [])

    def test_second_run_replaces_the_previous_bundle(self):
        gone = "https://textimages.sefaria.org/gone.png"
        failed = "https://textimages.sefaria.org/failed.png"
        book_fixture(self.exports, gone, failed)
        self.assertEqual(fetch_textimages.run(self.exports, fetch=lambda _url: PNG)["stored"], 2)
        book_fixture(self.exports, failed)

        def fetch(_url):
            raise fetch_textimages.FinalError("http 404")

        report = fetch_textimages.run(self.exports, fetch=fetch)
        self.assertEqual(report["stored"], 0)
        self.assertEqual(report["failures"], [{"url": failed, "reason": "http 404"}])
        self.assertEqual(list((self.exports / "textimages").iterdir()), [])

    def test_missing_json_dir_reports_failure_and_clears_previous_bundle(self):
        bundle = self.exports / "textimages"
        bundle.mkdir()
        (bundle / "old-image").write_bytes(PNG)
        with patch.dict(os.environ, {"SEFARIA_EXPORT_PATH": str(self.exports)}):
            self.assertEqual(fetch_textimages.main(), 0)
        self.assertEqual(list(bundle.iterdir()), [])
        report = json.loads((self.exports / "metadata" / "textimages_report.json").read_text(encoding="utf-8"))
        self.assertIn("scan_error", report)

    def test_write_failure_is_reported(self):
        url = "https://textimages.sefaria.org/w.png"
        book_fixture(self.exports, url)
        with patch.object(fetch_textimages, "atomic_write", side_effect=OSError("disk full")):
            report = fetch_textimages.run(self.exports, fetch=lambda _url: PNG)
        self.assertEqual(report["failures"], [{"url": url, "reason": "write failed: disk full"}])


class ImageValidationTest(unittest.TestCase):
    def test_decodes_supported_rasters_and_accepts_svg(self):
        for format in ("PNG", "JPEG", "GIF", "WEBP"):
            with self.subTest(format=format):
                self.assertIsNone(fetch_textimages.rejection_reason(raster_bytes(format)))
        svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>'
        self.assertIsNone(fetch_textimages.rejection_reason(svg))

    def test_rejects_incomplete_images_and_non_image_responses(self):
        bodies = (
            PNG[:-1], raster_bytes("GIF")[:-1], raster_bytes("JPEG")[:-2], b"<svg><path>", b'{"error":"backend down"}',
            b"plain text", b"<?xml version='1.0'?><html/>",
        )
        for body in bodies:
            with self.subTest(body=body[:32]):
                self.assertIsNotNone(fetch_textimages.rejection_reason(body))

    def test_bounds_total_decoded_pixels_for_animations(self):
        output = io.BytesIO()
        with Image.new("RGB", (2, 2), "black") as first, Image.new("RGB", (2, 2), "white") as second:
            first.save(output, format="GIF", save_all=True, append_images=[second])
        with patch.object(fetch_textimages, "MAX_IMAGE_PIXELS", 7):
            self.assertEqual(fetch_textimages.rejection_reason(output.getvalue()), "too-many-image-pixels")


class HttpDownloadTest(unittest.TestCase):
    def download(self, url, waits):
        clock = VirtualClock()

        def sleep(seconds):
            waits.append(seconds)
            clock.sleep(seconds)

        throttle = fetch_textimages.Throttle(1, clock=clock.monotonic, sleep=sleep)
        return fetch_textimages.download(url, throttle=throttle)

    def start_server(self, responses):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers, body = responses[min(len(calls), len(responses) - 1)]
                calls.append(self.path)
                self.send_response(status)
                for header, value in headers.items():
                    self.send_header(header, str(value))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.dict(os.environ, {"no_proxy": "127.0.0.1"}))
        return f"http://127.0.0.1:{server.server_port}/diagram.png", calls

    def assertBackoffs(self, waits, steps):
        """Each wait is its step plus up to JITTER of it; a pool-wide pause is
        counted from the 429, so it can be a moment shorter by the time it is slept."""
        self.assertEqual(len(waits), len(steps), waits)
        for wait, step in zip(waits, steps):
            self.assertGreaterEqual(wait, step - 0.05)
            self.assertLessEqual(wait, step * (1 + fetch_textimages.JITTER))

    def test_short_response_is_retried_against_real_http_server(self):
        headers = {"Content-Type": "image/png", "Content-Length": len(PNG)}
        url, calls = self.start_server([(200, headers, PNG[:17]), (200, headers, PNG)])
        backoffs = []
        self.assertEqual(self.download(url, backoffs), PNG)
        self.assertEqual(len(calls), 2)
        self.assertBackoffs(backoffs, [2])

    def test_retries_transient_status_but_not_definitive_status(self):
        headers = {"Content-Length": len(PNG)}
        url, calls = self.start_server([(503, {}, b""), (429, {}, b""), (200, headers, PNG)])
        backoffs = []
        self.assertEqual(self.download(url, backoffs), PNG)
        self.assertEqual(len(calls), 3)
        self.assertBackoffs(backoffs, [2, 6])
        url, calls = self.start_server([(404, {}, b"")])
        with self.assertRaisesRegex(fetch_textimages.FinalError, "http 404"):
            self.download(url, backoffs)
        self.assertEqual(len(calls), 1)

    def test_429_waits_at_least_the_retry_after_seconds(self):
        url, calls = self.start_server([(429, {"Retry-After": "40"}, b""), (200, {"Content-Length": len(PNG)}, PNG)])
        waits = []
        self.assertEqual(self.download(url, waits), PNG)
        self.assertEqual(len(calls), 2)
        # The wait is measured from the moment the 429 was read.
        self.assertGreaterEqual(sum(waits), 39.9)
        self.assertLess(sum(waits), 60)

    def test_429_retry_after_may_be_an_http_date(self):
        # An HTTP-date has one-second resolution: 61 s ahead is more than 60 s.
        retry_at = email.utils.formatdate(time.time() + 61, usegmt=True)
        url, calls = self.start_server([(429, {"Retry-After": retry_at}, b""), (200, {"Content-Length": len(PNG)}, PNG)])
        waits = []
        self.assertEqual(self.download(url, waits), PNG)
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(sum(waits), 59.5)
        self.assertLess(sum(waits), 90)

    def test_oversized_and_partial_content_responses_are_left_out(self):
        limit = len(PNG)
        cases = (
            (200, {"Content-Length": limit + 1}, "oversized"),
            (200, {}, "oversized"),
            (206, {"Content-Length": len(PNG)}, "unexpected http 206"),
        )
        for status, headers, expected in cases:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                url, calls = self.start_server([(status, headers, PNG + b"x")])
                out = Path(tmp)
                with patch.object(fetch_textimages, "MAX_IMAGE_BYTES", limit):
                    reason = fetch_textimages.fetch_one(url, out, fetch_textimages.http_get, sleep=lambda _: None)
                self.assertIn(expected, reason)
                self.assertEqual(len(calls), 1)
                self.assertEqual(list(out.iterdir()), [])


class RateLimitTest(unittest.TestCase):
    """Run 50630136242 (20.12): textimages.sefaria.org answered 429 for 536 of
    952 images. Each got two short backoffs and was left out, the step exited
    0, and the release went out without them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.exports = Path(tmp.name)

    def serve(self, respond):
        """A local stand-in for textimages.sefaria.org; returns a fetch that uses it through http_get."""

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers, body = respond(self.path.lstrip("/"))
                self.send_response(status)
                for header, value in headers.items():
                    self.send_header(header, str(value))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.dict(os.environ, {"no_proxy": "127.0.0.1"}))
        base = f"http://127.0.0.1:{server.server_port}"
        return lambda url: fetch_textimages.http_get(f"{base}/{fetch_textimages.cache_name(url)}")

    def finish_within(self, seconds, call):
        outcome = []

        def target():
            try:
                outcome.append((True, call()))
            except BaseException as error:  # handed to the test thread below
                outcome.append((False, error))

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(seconds)
        self.assertTrue(outcome, f"did not finish within {seconds} s")
        ok, value = outcome[0]
        if not ok:
            raise value
        return value

    def run_main(self, fetch):
        """main() as the pipeline runs it, with the network and the clock replaced."""
        real_run = fetch_textimages.run
        clock = VirtualClock()
        out = io.StringIO()
        with patch.dict(os.environ, {"SEFARIA_EXPORT_PATH": str(self.exports)}), \
                patch.object(fetch_textimages, "run", lambda exports: real_run(
                    exports, fetch=fetch, sleep=clock.sleep, clock=clock.monotonic)), \
                redirect_stdout(out):
            code = fetch_textimages.main()
        report = json.loads((self.exports / "metadata" / "textimages_report.json").read_text(encoding="utf-8"))
        return code, report, out.getvalue()

    def test_a_429_window_costs_no_image_when_retry_after_is_honoured(self):
        clock = VirtualClock()
        refused = []

        def respond(_path):
            # Retry-After: 120 from time 0. The client counts from the moment
            # it read the answer, so the window closes a second early here.
            if clock.now < 119:
                refused.append(clock.now)
                return 429, {"Retry-After": "120"}, b""
            return 200, {"Content-Length": len(PNG)}, PNG

        fetch = self.serve(respond)
        book_fixture(self.exports, *image_urls("figure", 10))
        # One worker, so the virtual clock is that worker's own time.
        with patch.object(fetch_textimages, "PARALLELISM", 1):
            report = self.finish_within(30, lambda: fetch_textimages.run(
                self.exports, fetch=fetch, sleep=clock.sleep, clock=clock.monotonic))
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["stored"], 10)
        self.assertEqual(len(refused), 1, "requests went out before Retry-After had passed")

    def test_a_429_holds_back_every_worker_and_lowers_parallelism(self):
        workers = 4
        trigger, *others = image_urls("figure", 13)
        book_fixture(self.exports, trigger, *others)
        lock = threading.Lock()
        events = []  # (kind, thread, seconds)
        held = threading.Semaphore(0)
        released = threading.Event()
        answered = []
        in_flight_after_429 = [0, 0]  # now, peak

        def respond(path):
            if path == fetch_textimages.cache_name(trigger) and not answered:
                # Refuse only once every other worker has a request in flight,
                # so none of them can have started after the 429 unnoticed.
                for _ in range(workers - 1):
                    held.acquire(timeout=5)
                answered.append(path)
                return 429, {"Retry-After": "30"}, b""
            if not released.is_set():
                held.release()
                released.wait(5)
            return 200, {"Content-Length": len(PNG)}, PNG

        http_fetch = self.serve(respond)

        def fetch(url):
            me = threading.get_ident()
            with lock:
                after_429 = any(kind == "429" for kind, _, _ in events)
                events.append(("start", me, time.monotonic()))
                if after_429:
                    in_flight_after_429[0] += 1
                    in_flight_after_429[1] = max(in_flight_after_429)
            try:
                return http_fetch(url)
            except OSError:
                with lock:
                    events.append(("429", me, time.monotonic()))
                raise
            finally:
                if after_429:
                    with lock:
                        in_flight_after_429[0] -= 1

        def sleep(seconds):
            with lock:
                events.append(("sleep", threading.get_ident(), seconds))
            released.set()
            time.sleep(seconds)

        with patch.object(fetch_textimages, "PARALLELISM", workers), \
                patch.object(fetch_textimages, "BACKOFF_SECONDS", (0.02, 0.06)), \
                patch.object(fetch_textimages, "RETRY_AFTER_CAP_SECONDS", 0.1), \
                patch.object(fetch_textimages, "JITTER", 0):
            report = self.finish_within(30, lambda: fetch_textimages.run(self.exports, fetch=fetch, sleep=sleep))
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["stored"], 13)
        first_429 = next(i for i, (kind, _, _) in enumerate(events) if kind == "429")
        refused_at = events[first_429][2]
        for i, (kind, _thread, started_at) in enumerate(events):
            if kind == "start" and i > first_429:
                self.assertGreaterEqual(started_at - refused_at, 0.09,
                                        f"request {i} went out without waiting for Retry-After")
        self.assertLessEqual(in_flight_after_429[1], workers // 2)

    def test_no_request_starts_after_the_time_budget(self):
        clock = VirtualClock()
        requested_at = []

        def respond(_path):
            requested_at.append(clock.now)
            return 429, {"Retry-After": "100"}, b""

        fetch = self.serve(respond)
        urls = image_urls("figure", 12)
        book_fixture(self.exports, *urls)
        with patch.object(fetch_textimages, "PARALLELISM", 1):
            report = self.finish_within(30, lambda: fetch_textimages.run(
                self.exports, fetch=fetch, sleep=clock.sleep, clock=clock.monotonic))
        budget = fetch_textimages.TIME_BUDGET_SECONDS
        self.assertLessEqual(max(requested_at), budget)
        self.assertLessEqual(clock.now, budget)
        self.assertEqual(report["stored"], 0)
        self.assertEqual(report["transient_failures"], 12)
        reasons = [failure["reason"] for failure in report["failures"]]
        # Images reached keep the error they got; the rest were never tried.
        self.assertEqual(reasons[0], "TransientHTTPError: http 429")
        self.assertEqual(reasons[-1], f"TimeoutError: {fetch_textimages.OUT_OF_TIME}")
        self.assertEqual(set(reasons), {reasons[0], reasons[-1]})

    def test_temporary_failures_get_another_pass(self):
        flaky, steady = image_urls("figure", 2)
        book_fixture(self.exports, flaky, steady)
        attempts = Counter()

        def fetch(url):
            attempts[url] += 1
            if url == flaky and attempts[url] <= 3:
                raise OSError("http 503")
            return PNG

        clock = VirtualClock()
        report = fetch_textimages.run(self.exports, fetch=fetch, sleep=clock.sleep, clock=clock.monotonic)
        self.assertEqual(report, {"attempted": 2, "stored": 2, "failures": []})
        self.assertEqual(attempts[flaky], 4)

    # SeforimLibrary refuses a library build with more than 20 images it could
    # not embed (IMAGE_EMBED_MAX_FAILURES in manual-generate-release.yml).
    def test_more_temporary_failures_than_the_library_tolerates_fail_the_step(self):
        book_fixture(self.exports, *image_urls("figure", 21))

        def fetch(_url):
            raise OSError("http 429")

        code, report, out = self.run_main(fetch)
        self.assertEqual(code, 1)
        self.assertEqual(len(report["failures"]), 21)
        self.assertIn("::error::", out)

    def test_temporary_failures_within_the_library_limit_do_not_fail_the_step(self):
        book_fixture(self.exports, *image_urls("figure", 20))

        def fetch(_url):
            raise OSError("http 429")

        code, report, _out = self.run_main(fetch)
        self.assertEqual(code, 0)
        self.assertEqual(len(report["failures"]), 20)

    def test_definitive_failures_never_fail_the_step(self):
        missing = image_urls("missing", 25)
        broken = image_urls("broken", 5)
        book_fixture(self.exports, *missing, *broken)

        def fetch(url):
            if url in missing:
                raise fetch_textimages.FinalError("http 404")
            return PNG[:-1]

        code, report, _out = self.run_main(fetch)
        self.assertEqual(code, 0)
        self.assertEqual(len(report["failures"]), 30)
        self.assertNotIn("transient_failures", report)

    def test_report_of_a_run_without_temporary_failures_keeps_its_shape(self):
        stored, missing, broken = image_urls("figure", 3)
        book_fixture(self.exports, stored, missing, broken)

        def fetch(url):
            if url == missing:
                raise fetch_textimages.FinalError("http 404")
            return PNG if url == stored else PNG[:-1]

        code, report, _out = self.run_main(fetch)
        self.assertEqual(code, 0)
        self.assertEqual(report, {
            "attempted": 3,
            "stored": 1,
            "failures": [{"url": missing, "reason": "http 404"}, {"url": broken, "reason": "incomplete-image"}],
        })
        self.assertEqual(
            sorted(p.name for p in (self.exports / "textimages").iterdir()),
            sorted([fetch_textimages.cache_name(stored), fetch_textimages.cache_name(stored) + ".url"]),
        )


class RetryPolicyTest(unittest.TestCase):
    def test_expired_budget_blocks_unthrottled_requests(self):
        clock = VirtualClock()
        throttle = fetch_textimages.Throttle(1, clock=clock.monotonic, sleep=clock.sleep)
        clock.now = 2
        calls = []
        with self.assertRaisesRegex(TimeoutError, fetch_textimages.OUT_OF_TIME):
            fetch_textimages.download("unused", fetch=lambda url: calls.append(url) or PNG,
                                      throttle=throttle, deadline=1)
        self.assertEqual(calls, [])

    def test_waiting_for_a_slot_stops_at_the_deadline(self):
        throttle = fetch_textimages.Throttle(1)
        self.assertTrue(throttle.acquire(math.inf))
        results = []
        worker = threading.Thread(target=lambda: results.append(throttle.acquire(time.monotonic() + 0.05)))
        worker.start()
        try:
            worker.join(1)
            self.assertEqual(results, [False], "slot waiter ignored its deadline")
        finally:
            throttle.release()
            worker.join(1)

    def test_last_429_still_holds_back_the_next_image(self):
        clock = VirtualClock()
        throttle = fetch_textimages.Throttle(4, clock=clock.monotonic, sleep=clock.sleep)
        failures = iter([OSError("offline"), OSError("offline"),
                         fetch_textimages.TransientHTTPError(429, 30)])

        def fail(_url):
            raise next(failures)

        with self.assertRaises(fetch_textimages.TransientHTTPError):
            fetch_textimages.download("first", fetch=fail, throttle=throttle)
        refused_at = clock.now
        starts = []
        self.assertEqual(fetch_textimages.download(
            "next", fetch=lambda _: starts.append(clock.now) or PNG, throttle=throttle), PNG)
        self.assertGreaterEqual(starts[0] - refused_at, 30)
        self.assertEqual(throttle.limit, 2)

    def test_a_retry_sweep_does_not_reduce_concurrency(self):
        clock = VirtualClock()
        attempts = []
        original = fetch_textimages.Throttle
        throttles = []

        def make_throttle(*args, **kwargs):
            throttle = original(*args, **kwargs)
            throttles.append(throttle)
            return throttle

        def fetch(_url):
            attempts.append(throttles[0].limit)
            if len(attempts) <= 3:
                raise OSError("offline")
            return PNG

        with tempfile.TemporaryDirectory() as tmp, patch.object(fetch_textimages, "Throttle", make_throttle):
            root = Path(tmp)
            book_fixture(root, *image_urls("figure", 1))
            report = fetch_textimages.run(root, fetch=fetch, sleep=clock.sleep, clock=clock.monotonic)
        self.assertEqual(report["stored"], 1)
        self.assertEqual(attempts, [fetch_textimages.PARALLELISM] * 4)

    def test_retry_after_cap_does_not_grow_with_jitter(self):
        with patch.object(fetch_textimages.random, "uniform", return_value=1.25):
            delay = fetch_textimages.retry_delay(6, fetch_textimages.TransientHTTPError(429, 86_400))
        self.assertEqual(delay, fetch_textimages.RETRY_AFTER_CAP_SECONDS)

    def test_a_429_pause_is_registered_before_another_worker_gets_the_slot(self):
        clock = VirtualClock()
        throttle = fetch_textimages.Throttle(1, clock=clock.monotonic, sleep=clock.sleep)
        released = threading.Event()
        next_started = threading.Event()
        starts = []
        real_release = throttle.release

        def release():
            real_release()
            if threading.current_thread() is not worker:
                released.set()
                self.assertTrue(next_started.wait(1))

        def competitor():
            released.wait(1)
            fetch_textimages.download("next", throttle=throttle,
                                      fetch=lambda _: starts.append(clock.now) or next_started.set() or PNG)

        worker = threading.Thread(target=competitor)
        worker.start()

        def refuse(_url):
            raise fetch_textimages.TransientHTTPError(429, 30)

        with patch.object(throttle, "release", side_effect=release), \
                patch.object(fetch_textimages, "BACKOFF_SECONDS", ()):
            try:
                with self.assertRaises(fetch_textimages.TransientHTTPError):
                    fetch_textimages.download("refused", throttle=throttle, fetch=refuse)
            finally:
                released.set()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertGreaterEqual(starts[0], 30)

    def test_retry_after_is_delay_seconds_or_an_http_date(self):
        parse = fetch_textimages.retry_after_seconds
        now = lambda: 1_000_000_000.0  # 2001-09-09T01:46:40Z
        self.assertEqual(parse("120", now), 120)
        self.assertEqual(parse(" 0 ", now), 0)
        self.assertEqual(parse("Sun, 09 Sep 2001 01:48:40 GMT", now), 120)
        self.assertEqual(parse("Sun, 09 Sep 2001 01:40:00 GMT", now), 0)  # already past
        for value in (None, "", "-5", "1.5", "soon", "١٢", "Sun, 99 Foo 2001"):
            with self.subTest(value=value):
                self.assertIsNone(parse(value, now))

    def test_retry_after_is_capped_and_never_shortens_the_backoff(self):
        delay = fetch_textimages.retry_delay
        cap = fetch_textimages.RETRY_AFTER_CAP_SECONDS
        most = 1 + fetch_textimages.JITTER
        for retry_after, step, low in ((86_400, 2, cap), (1, 6, 6), (None, 6, 6), (40, 2, 40)):
            with self.subTest(retry_after=retry_after, step=step):
                wait = delay(step, fetch_textimages.TransientHTTPError(429, retry_after))
                self.assertGreaterEqual(wait, low)
                self.assertLessEqual(wait, low * most)

    def test_429_or_retry_after_slows_the_whole_pool(self):
        slows = fetch_textimages.asks_to_slow_down
        Error = fetch_textimages.TransientHTTPError
        self.assertTrue(slows(Error(429)))
        self.assertTrue(slows(Error(503, 5)))
        self.assertFalse(slows(Error(503)))
        self.assertFalse(slows(TimeoutError("timed out")))

    def test_each_pause_halves_parallelism_once(self):
        clock = VirtualClock()
        throttle = fetch_textimages.Throttle(16, clock=clock.monotonic, sleep=clock.sleep)
        with redirect_stdout(io.StringIO()):
            throttle.pause(10)
            throttle.pause(5)  # a request that was already in flight
            self.assertEqual(throttle.limit, 8)
            self.assertTrue(throttle.acquire(deadline=60))
            self.assertEqual(clock.now, 10)
            throttle.release()
            for expected in (4, 2, 1, 1):
                throttle.pause(1)
                self.assertTrue(throttle.acquire(deadline=60))
                throttle.release()
                self.assertEqual(throttle.limit, expected)
            throttle.pause(100)
            self.assertFalse(throttle.acquire(deadline=60))

    def test_http_get_keeps_status_and_retry_after(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(503)
                self.send_header("Retry-After", "7")
                self.end_headers()

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.dict(os.environ, {"no_proxy": "127.0.0.1"}))
        with self.assertRaises(fetch_textimages.TransientHTTPError) as caught:
            fetch_textimages.http_get(f"http://127.0.0.1:{server.server_port}/x.png")
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (503, 7))
        self.assertEqual(str(caught.exception), "http 503")


class KeptImagesTest(unittest.TestCase):
    """The previous export's images are used only while the bucket still holds the same bytes."""

    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.exports, self.kept = workspace / "exports", workspace / "textimages-cache"
        self.exports.mkdir()
        self.kept.mkdir()

    def keep(self, url, data):
        (self.kept / fetch_textimages.cache_name(url)).write_bytes(data)

    def export(self, listing, *urls):
        """The report, and the images that were still downloaded."""
        book_fixture(self.exports, *urls)
        downloaded, out = [], io.StringIO()

        def fetch(url):
            downloaded.append(url)
            return PNG

        with redirect_stdout(out):
            report = fetch_textimages.run(self.exports, fetch=fetch, listing=listing)
        return report, sorted(downloaded), out.getvalue()

    def test_only_an_image_the_server_changed_or_no_longer_lists_is_downloaded(self):
        plain, encoded, changed, unlisted = (
            "https://textimages.sefaria.org/a/same.png",
            "https://storage.googleapis.com/textimages.sefaria.org/a/%D7%90%20b.png",
            "https://textimages.sefaria.org/changed.png", "https://textimages.sefaria.org/unlisted.png")
        kept = raster_bytes("PNG", "red")
        for url in (plain, encoded, changed, unlisted):
            self.keep(url, kept)
        md5 = hashlib.md5(kept).hexdigest()
        listing = {"a/same.png": md5, "a/\u05d0 b.png": md5, "changed.png": hashlib.md5(PNG).hexdigest()}
        report, downloaded, _ = self.export(lambda: listing, plain, encoded, changed, unlisted)
        self.assertEqual(downloaded, [changed, unlisted])
        self.assertEqual(report, {"attempted": 4, "stored": 4, "failures": [], "reused": 2})
        bundle = self.exports / "textimages"
        for url, data in ((plain, kept), (encoded, kept), (changed, PNG), (unlisted, PNG)):
            name = fetch_textimages.cache_name(url)
            self.assertEqual((bundle / name).read_bytes(), data)
            self.assertEqual((bundle / (name + ".url")).read_text(encoding="utf-8"), url)

    def test_percent_escaped_names_never_reuse_a_different_literal_object(self):
        url = "https://textimages.sefaria.org/a%20b.png"
        kept = raster_bytes("PNG", "red")
        self.keep(url, kept)
        report, downloaded, _ = self.export(lambda: {
            "a%20b.png": hashlib.md5(kept).hexdigest(),
            "a b.png": hashlib.md5(PNG).hexdigest(),
        }, url)
        self.assertEqual(downloaded, [url])
        self.assertNotIn("reused", report)

    def test_a_generation_query_is_downloaded_even_if_the_current_object_matches(self):
        url = "https://textimages.sefaria.org/a.png?generation=123"
        self.keep(url, PNG)
        report, downloaded, _ = self.export(lambda: {
            "a.png": hashlib.md5(PNG).hexdigest(),
            "a.png?generation=123": hashlib.md5(PNG).hexdigest(),
        }, url)
        self.assertEqual(downloaded, [url])
        self.assertNotIn("reused", report)

    def test_an_empty_cache_does_not_need_a_bucket_listing(self):
        report, downloaded, _ = self.export(lambda: self.fail("listed empty cache"),
                                             "https://textimages.sefaria.org/a.png")
        self.assertEqual(report["stored"], 1)
        self.assertEqual(len(downloaded), 1)

    def test_malformed_bucket_responses_fall_back_to_downloads(self):
        url = "https://textimages.sefaria.org/a.png"
        self.keep(url, PNG)
        for page in ([], {"items": None}, {"items": [{}]},
                     {"items": [{"name": "a.png", "md5Hash": 12}]},
                     {"items": [{"name": "a.png", "md5Hash": "YQ=="}]},
                     {"items": [{"name": "a.png", "md5Hash": "?"}]}):
            with self.subTest(page=page), patch.object(fetch_textimages.urllib.request, "urlopen",
                                                       return_value=io.BytesIO(json.dumps(page).encode())):
                report, downloaded, out = self.export(fetch_textimages.bucket_md5, url)
                self.assertEqual(downloaded, [url])
                self.assertEqual(report["stored"], 1)
                self.assertIn("::warning::", out)

    def test_repeated_page_tokens_stop_listing_and_fall_back_to_downloads(self):
        url = "https://textimages.sefaria.org/a.png"
        self.keep(url, PNG)
        def response(*args, **kwargs):
            return io.BytesIO(b'{"nextPageToken":"same"}')
        with patch.object(fetch_textimages.urllib.request, "urlopen", side_effect=response) as request:
            report, downloaded, out = self.export(fetch_textimages.bucket_md5, url)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(downloaded, [url])
        self.assertIn("::warning::", out)

    def test_a_kept_image_is_validated_like_a_downloaded_one(self):
        url, broken = "https://textimages.sefaria.org/a.png", PNG[:-1]
        self.keep(url, broken)
        report, downloaded, _ = self.export(lambda: {"a.png": hashlib.md5(broken).hexdigest()}, url)
        self.assertEqual(downloaded, [url])
        self.assertNotIn("reused", report)

    def test_without_a_listing_every_image_is_downloaded(self):
        def listing():
            raise OSError("bucket unavailable")

        url = "https://textimages.sefaria.org/a.png"
        self.keep(url, PNG)
        report, downloaded, out = self.export(listing, url)
        self.assertEqual(downloaded, [url])
        self.assertEqual(report["stored"], 1)
        self.assertIn("::warning::", out)

    def test_without_kept_images_the_bucket_is_not_listed(self):
        self.kept.rmdir()
        self.assertEqual(self.export(lambda: self.fail("listed"), "https://textimages.sefaria.org/a.png")[0]["stored"], 1)

    def test_the_bucket_is_listed_to_its_last_page(self):
        queries = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                queries.append(self.path)
                second = "pageToken=n%2B1" in self.path
                page = {"items": [{"name": "b.png", "md5Hash": base64.b64encode(b"\x02" * 16).decode()}, {"name": "composite"}]} \
                    if second else {"nextPageToken": "n+1", "items": [
                        {"name": "a.png", "md5Hash": base64.b64encode(b"\x01" * 16).decode()}]}
                body = json.dumps(page).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        with patch.dict(os.environ, {"no_proxy": "127.0.0.1"}), \
                patch.object(fetch_textimages, "LISTING_URL", f"http://127.0.0.1:{server.server_port}/o"):
            self.assertEqual(fetch_textimages.bucket_md5(), {"a.png": "01" * 16, "b.png": "02" * 16})
        self.assertEqual(len(queries), 2)


class PipelineTest(unittest.TestCase):
    def test_the_previous_images_are_restored_in_the_background_before_the_export(self):
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        restore = workflow.index("- name: Restore the previous export's images (background)\n")
        self.assertLess(workflow.index("- name: Resolve the exact previous immutable release\n"), restore)
        self.assertLess(restore, workflow.index("- name: Run export pipeline via Docker Compose\n"))
        step = workflow[restore:workflow.index("- name:", restore + 1)]
        self.assertIn("if: steps.previous.outputs.tag != ''", step)
        # Compose would create a missing mount point as root, and the restore could not write to it.
        self.assertIn("mkdir -p textimages-cache\n", step)
        self.assertIn('nohup bash ./restore_textimages.sh "$PREVIOUS_TAG" > textimages-restore.log 2>&1 &', step)
        self.assertIn("- ./textimages-cache:/app/textimages-cache\n", (ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
        self.assertIn("textimages-cache/\n", (ROOT / ".dockerignore").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("zstd") and shutil.which("bash") and os.name == "posix", "needs bash, tar and zstd")
    def test_the_restore_takes_only_the_images_out_of_a_split_archive(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("json/book.json", "textimages/abc", "textimages/abc.url"):
            (root / "exports" / name).parent.mkdir(parents=True, exist_ok=True)
            (root / "exports" / name).write_text(name, encoding="utf-8")
        assets = root / "assets"
        assets.mkdir()
        subprocess.run("tar -cf - -C exports . | zstd -q | split -b 100 -d -a 2 - assets/sefaria-exports-T.tar.zst.part-",
                       shell=True, cwd=root, check=True)
        self.assertGreater(len(list(assets.iterdir())), 1)
        (root / "gh").write_text(f"""#!/usr/bin/env bash
[ "$1 $2 $3 $4 $5" = "release download T --repo o/r" ] || exit 9
while [ "$1" != --dir ]; do shift; done
cp {assets}/* "$2"
""", encoding="utf-8")
        (root / "gh").chmod(0o755)
        (root / "textimages-cache").mkdir()
        subprocess.run(["bash", str(ROOT / "restore_textimages.sh"), "T"], cwd=root, check=True, env={
            **os.environ, "PATH": f"{root}:{os.environ['PATH']}", "GITHUB_REPOSITORY": "o/r"})
        self.assertEqual({p.name: p.read_text(encoding="utf-8") for p in (root / "textimages-cache").iterdir()},
                         {"abc": "textimages/abc", "abc.url": "textimages/abc.url"})

    def test_images_are_fetched_after_the_manifest_and_before_the_archive(self):
        entrypoint = (ROOT / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertLess(entrypoint.index("./15a_generate_manifest.sh"), entrypoint.index("./16a_fetch_textimages.sh"))
        self.assertLess(entrypoint.index("./16a_fetch_textimages.sh"), entrypoint.index('touch "$TEXTS_FINAL" "$EXPORT_FINAL"'))

    def test_a_failed_image_step_stops_the_release_before_anything_is_published(self):
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

        def step(name):
            start = workflow.index(f"- name: {name}\n")
            return start, workflow[start:workflow.index("- name:", start + 1)]

        export_at, export = step("Run export pipeline via Docker Compose")
        self.assertNotIn("continue-on-error", export)
        # A failed step ends entrypoint.sh before 17 builds the archive, and
        # nothing is collected, uploaded or published without one.
        collect_at, collect = step("Collect required release inputs")
        self.assertIn("[[ ${#archives[@]} -gt 0 ]]", collect)
        self.assertNotIn("if:", collect)
        self.assertLess(export_at, collect_at)
        self.assertLess(collect_at, workflow.index("- name: Create draft and upload immutable assets"))
        self.assertLess(collect_at, workflow.index("- name: Publish verified release last"))

    @unittest.skipUnless(shutil.which("bash") and shutil.which("sha256sum"), "manifest tools unavailable")
    def test_manifest_excludes_previous_bundle_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exports = root / "exports"
            book_fixture(exports)
            bundle = exports / "textimages"
            bundle.mkdir()
            (bundle / "old-image").write_bytes(PNG)
            metadata = exports / "metadata"
            metadata.mkdir()
            (metadata / "textimages_report.json").write_text("{}", encoding="utf-8")
            (metadata / "export_report.json").write_text("{}", encoding="utf-8")
            env = {**os.environ, "SEFARIA_EXPORT_PATH": str(exports), "GITHUB_WORKSPACE": str(root)}
            result = subprocess.run(
                ["bash", str(ROOT / "15a_generate_manifest.sh")], env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = (root / "output" / "manifest.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                [line.split("  ", 1)[1] for line in lines],
                ["./json/Talmud/Sukkah/merged.json", "./metadata/export_report.json"],
            )


if __name__ == "__main__":
    unittest.main()

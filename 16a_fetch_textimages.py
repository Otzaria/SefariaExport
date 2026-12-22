#!/usr/bin/env python3
"""Download every textimages.sefaria.org image the export references into exports/textimages/.

SeforimLibrary can embed these images directly from the export. Layout, URL
grammar and request encoding mirror its SefariaImageEmbedder:
`<sha256(url)>` holds the bytes, `<sha256(url)>.url` the URL that produced them.

Definitive image failures (404, a broken, oversized or placeholder image) are
reported and left out. Temporary ones (408, 429, 5xx, timeouts, dropped
connections) are retried: a 429 or a Retry-After holds back every worker for
as long as the server asked, and images still failing get further passes
within a time budget. If more temporary failures remain than the library
build accepts, the step fails, so the export is never packaged or published
without them. Every run starts with an empty bundle so an earlier export
cannot contribute stale files: an image kept from the previous export
(textimages-cache/, see restore_textimages.sh) is used only while Sefaria's
bucket lists the same MD5 for it.
"""
import base64
import email.utils
import hashlib
import http.client
import io
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from pathlib import Path

from PIL import Image, ImageSequence

URL_MARKER = b"textimages.sefaria.org/"
# The public bucket behind the host, 1,000 objects a page (2 pages on 2026-12-22).
LISTING_URL = "https://storage.googleapis.com/storage/v1/b/textimages.sefaria.org/o"
URL_RE = re.compile(
    r"https://(?:storage\.googleapis\.com/)?textimages\.sefaria\.org/[^\"'<>\\\n\r\t]+"
)
TRAILING = " \\'\",.;)]}"
REQUEST_UNSAFE = set(' "<>\\^`{|}')
MAX_IMAGE_BYTES = 5 * 1024 * 1024
# A small compressed file can still be expensive to decode. Count all frames.
MAX_IMAGE_PIXELS = 25_000_000
RASTER_FORMATS = ("PNG", "JPEG", "GIF", "WEBP")
RASTER_TRAILERS = {"PNG": bytes.fromhex("0000000049454e44ae426082"), "GIF": b";"}
SVG_ROOTS = {"svg", "{http://www.w3.org/2000/svg}svg"}
# Within a pass an image gets len(BACKOFF_SECONDS) + 1 attempts. Images still
# failing on a temporary error get another pass after each SWEEP_PAUSE_SECONDS.
# Each backoff is its step times 1 to 1 + JITTER, so workers spread out.
BACKOFF_SECONDS = (2, 6)
SWEEP_PAUSE_SECONDS = (30, 90, 270)
JITTER = 0.25
# A longer Retry-After is waited out up to this, then the request is retried.
RETRY_AFTER_CAP_SECONDS = 120
# No request starts after this. A green weekly spends ~30 s here and ~25 of
# the job's 360 minutes overall (release.yml timeout-minutes).
TIME_BUDGET_SECONDS = 20 * 60
# More temporary failures than this fail the step before the archive is built.
# SeforimLibrary refuses a library build with more than 20 images it could not
# embed (IMAGE_EMBED_MAX_FAILURES in manual-generate-release.yml).
MAX_TRANSIENT_FAILURES = 20
OUT_OF_TIME = "time budget exhausted"
PARALLELISM = 16
USER_AGENT = "SefariaExport-textimages/1.0"
# SHA-256 of the picture NetFree serves instead of an image; keep in step with
# SeforimLibrary's SefariaImageEmbedder.FILTER_PLACEHOLDER_SHA256.
FILTER_PLACEHOLDER_SHA256 = frozenset(
    {"1a00712621da6964deac5b491a5532e15c8854c00de7fba692818e0e042db311"}
)


class FinalError(Exception):
    """A definitive answer; retrying only delays the run."""


class TransientHTTPError(OSError):
    """408, 429 or 5xx, with the server's Retry-After in seconds if it sent one."""

    def __init__(self, status: int, retry_after: float | None = None):
        super().__init__(f"http {status}")
        self.status = status
        self.retry_after = retry_after


class TransientReason(str):
    """A failure reason that a later attempt may clear."""


class Throttle:
    """Shared by all workers. A pause holds back every new request, not only
    the refused one. Each new throttle incident halves how many requests may
    be in flight; a scheduled retry sweep only pauses them."""

    def __init__(self, limit: int, clock=time.monotonic, sleep=time.sleep):
        self.limit = limit
        self.clock = clock
        self.sleep = sleep
        self._active = 0
        self._resume_at = -math.inf
        self._cond = threading.Condition()

    def pause(self, seconds: float, *, reduce_limit: bool = True) -> None:
        with self._cond:
            now = self.clock()
            # Requests already in flight come back refused too; they extend
            # the pause but do not count as another incident.
            new_incident = now >= self._resume_at
            if new_incident and reduce_limit:
                self.limit = max(1, self.limit // 2)
            self._resume_at = max(self._resume_at, now + seconds)
            limit = self.limit
            self._cond.notify_all()
        if new_incident:
            print(f"textimages: pausing new requests for {seconds:.0f} s, then at most {limit} at a time", flush=True)

    def acquire(self, deadline: float) -> bool:
        """Wait for the shared pause and a slot, without starting at or after the deadline."""
        while True:
            with self._cond:
                now = self.clock()
                resume_at = self._resume_at
                if now >= deadline or resume_at >= deadline:
                    return False
                if resume_at <= now:
                    if self._active < self.limit:
                        self._active += 1
                        return True
                    self._cond.wait(timeout=deadline - now if math.isfinite(deadline) else None)
                    continue
            self.sleep(max(0.0, resume_at - self.clock()))

    def release(self) -> None:
        with self._cond:
            self._active -= 1
            self._cond.notify_all()


def collect_urls(json_dir: Path) -> list[str]:
    urls = set()
    for path in json_dir.rglob("*"):
        if path.suffix.lower() != ".json" or not path.is_file():
            continue
        data = path.read_bytes()
        if URL_MARKER not in data:
            continue
        for match in URL_RE.finditer(data.decode("utf-8", errors="replace")):
            urls.add(match.group(0).rstrip(TRAILING))
    return sorted(urls)


def cache_name(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def encode_for_request(url: str) -> str:
    out = []
    for byte in url.encode("utf-8"):
        ch = chr(byte)
        out.append(ch if 0x21 <= byte <= 0x7E and ch not in REQUEST_UNSAFE else "%%%02X" % byte)
    return "".join(out)


def rejection_reason(data: bytes) -> str | None:
    if not data:
        return "empty"
    if len(data) > MAX_IMAGE_BYTES:
        return f"oversized ({len(data)} bytes)"
    if hashlib.sha256(data).hexdigest() in FILTER_PLACEHOLDER_SHA256:
        return "content-filter-placeholder"
    head = data[:512].decode("utf-8-sig", errors="replace").lstrip().lower()
    if head.startswith("<!doctype html") or head.startswith("<html"):
        return "html-instead-of-image"
    if head.startswith("<") or data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            root = ET.fromstring(data)
        except (ET.ParseError, LookupError, ValueError):
            return "invalid-svg-or-non-image"
        return None if root.tag in SVG_ROOTS else "not-an-image"

    try:
        with Image.open(io.BytesIO(data), formats=RASTER_FORMATS) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                return "too-many-image-pixels"
            # The decoder can render PNG/GIF pixels even if the file ends
            # before the final PNG IEND chunk or GIF trailer.
            trailer = RASTER_TRAILERS.get(image.format)
            if trailer and not data.endswith(trailer):
                return "incomplete-image"
            # PNG's verify checks chunk integrity. Reopen to also check that
            # the pixels decode, since verify is format-specific.
            image.verify()
        with Image.open(io.BytesIO(data), formats=RASTER_FORMATS) as image:
            pixels = 0
            for frame in ImageSequence.Iterator(image):
                pixels += frame.width * frame.height
                if pixels > MAX_IMAGE_PIXELS:
                    return "too-many-image-pixels"
                frame.load()
    except Image.DecompressionBombError:
        return "too-many-image-pixels"
    except (OSError, SyntaxError, ValueError, EOFError):
        return "invalid-or-unsupported-image"
    return None


def http_get(url: str) -> bytes:
    request = urllib.request.Request(
        encode_for_request(url), headers={"User-Agent": USER_AGENT, "Accept": "image/*"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status != 200:
                raise FinalError(f"unexpected http {response.status}")
            # http.client tracks the expected size only when Content-Length
            # governs framing. Its bounded read may return early without raising.
            expected = response.length
            if expected is not None and expected > MAX_IMAGE_BYTES:
                raise FinalError(f"oversized ({expected} bytes)")
            data = response.read(MAX_IMAGE_BYTES + 1)
            if expected is not None and len(data) != expected:
                raise OSError(f"incomplete response ({len(data)}/{expected} bytes)")
            return data
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in (408, 429) or error.code >= 500:
            retry_after = retry_after_seconds(error.headers.get("Retry-After") if error.headers else None)
            raise TransientHTTPError(error.code, retry_after) from error
        raise FinalError(f"http {error.code}") from error
    except http.client.HTTPException as error:  # e.g. IncompleteRead: the connection dropped mid-body
        raise OSError(str(error)) from error


def retry_after_seconds(value: str | None, now=time.time) -> float | None:
    """Retry-After as seconds from now: delay-seconds or an HTTP-date (RFC 9110, 10.2.3)."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, when.timestamp() - now())


def retry_delay(step: float, error: OSError) -> float:
    """Jitter the backoff, then honour Retry-After up to its cap."""
    delay = step * random.uniform(1, 1 + JITTER)
    retry_after = getattr(error, "retry_after", None)
    if retry_after is not None:
        delay = max(delay, min(retry_after, RETRY_AFTER_CAP_SECONDS))
    return delay


def asks_to_slow_down(error: OSError) -> bool:
    return isinstance(error, TransientHTTPError) and (error.status == 429 or error.retry_after is not None)


def download(url: str, fetch=http_get, sleep=time.sleep, throttle=None, deadline=math.inf) -> bytes:
    """Without a shared throttle, waits with `sleep` on a throttle of its own."""
    throttle = throttle or Throttle(1, sleep=sleep)
    failure = None
    for attempt in range(len(BACKOFF_SECONDS) + 1):
        if not throttle.acquire(deadline):
            break
        try:
            return fetch(url)
        except OSError as error:
            failure = error
            if asks_to_slow_down(error):
                # Register even the last response before releasing the slot:
                # otherwise a waiting worker can send through a known 429.
                step = BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)] if BACKOFF_SECONDS else 0
                throttle.pause(retry_delay(step, error))
        finally:
            throttle.release()
        if attempt == len(BACKOFF_SECONDS):
            break
        if not asks_to_slow_down(failure):
            delay = retry_delay(BACKOFF_SECONDS[attempt], failure)
            if throttle.clock() + delay >= deadline:
                break
            throttle.sleep(delay)
    raise failure or TimeoutError(OUT_OF_TIME)


def atomic_write(directory: Path, target: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def store(url: str, data: bytes, out_dir: Path) -> str | None:
    """Returns None once the image is in the bundle, else the reason it is left out."""
    reason = rejection_reason(data)
    if reason:
        return reason
    name = cache_name(url)
    try:
        atomic_write(out_dir, out_dir / (name + ".url"), url.encode("utf-8"))
        atomic_write(out_dir, out_dir / name, data)
    except OSError as error:
        return f"write failed: {error}"
    return None


def bucket_md5() -> dict[str, str]:
    """The MD5 of every object in Sefaria's bucket, by object name."""
    digests, query = {}, {"fields": "items(name,md5Hash),nextPageToken", "maxResults": "1000"}
    deadline, seen_tokens = time.monotonic() + 60, set()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("textimages bucket listing exceeded 60 seconds")
        with urllib.request.urlopen(f"{LISTING_URL}?{urllib.parse.urlencode(query)}", timeout=min(30, remaining)) as response:
            page = json.load(response)
        if not isinstance(page, dict) or not isinstance(page.get("items", []), list):
            raise ValueError("invalid textimages bucket listing")
        for item in page.get("items", []):
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise ValueError("invalid textimages bucket object")
            # Composite objects have no MD5 and must be downloaded normally.
            if "md5Hash" not in item:
                continue
            if not isinstance(item["md5Hash"], str):
                raise ValueError("invalid textimages bucket MD5")
            digest = base64.b64decode(item["md5Hash"], validate=True)
            if len(digest) != 16:
                raise ValueError("invalid textimages bucket MD5 length")
            digests[item["name"]] = digest.hex()
        token = page.get("nextPageToken")
        if token is None:
            return digests
        if not isinstance(token, str) or not token or token in seen_tokens:
            raise ValueError("invalid or repeated textimages bucket page token")
        seen_tokens.add(token)
        query["pageToken"] = token


def reuse_kept(urls: list[str], kept_dir: Path, out_dir: Path, listing, pool) -> set[str]:
    """Bundle the kept images that are still byte for byte what the bucket holds."""
    if not urls or not kept_dir.is_dir() or not any((kept_dir / cache_name(url)).is_file() for url in urls):
        return set()
    try:
        digests = listing()
    except (OSError, ValueError, http.client.HTTPException) as error:
        print(f"::warning::could not list the textimages bucket, downloading every image: {error}")
        return set()

    def reuse(url: str) -> bool:
        try:
            data = (kept_dir / cache_name(url)).read_bytes()
        except OSError:
            return False
        request = urllib.parse.urlsplit(encode_for_request(url))
        # Query parameters can select a specific generation or representation.
        # Resolve percent escapes exactly once, just as an HTTP request does;
        # a literal "%20" object is different from an object containing a space.
        if request.query:
            return False
        path = request.path.removeprefix("/")
        if request.netloc == "storage.googleapis.com":
            path = path.removeprefix("textimages.sefaria.org/")
        expected = digests.get(urllib.parse.unquote(path))
        return hashlib.md5(data).hexdigest() == expected and store(url, data, out_dir) is None

    return {url for url, reused in zip(urls, pool.map(reuse, urls)) if reused}


def fetch_one(url: str, out_dir: Path, fetch, sleep, throttle=None, deadline=math.inf) -> str | None:
    """Returns None on success, else the reason the image is left out:
    a TransientReason if a later attempt may still succeed."""
    try:
        data = download(url, fetch=fetch, sleep=sleep, throttle=throttle, deadline=deadline)
    except FinalError as error:
        return str(error)
    except OSError as error:
        return TransientReason(f"{type(error).__name__}: {error}")
    except ValueError as error:
        return f"{type(error).__name__}: {error}"
    return store(url, data, out_dir)


def run(exports_dir: Path, fetch=http_get, sleep=time.sleep, clock=time.monotonic, listing=bucket_md5) -> dict:
    out_dir = exports_dir / "textimages"
    # Clear before scanning, including when the scan fails. The packager tars
    # the entire tree, so an inability to clear stale files must stop it.
    try:
        shutil.rmtree(out_dir)
    except FileNotFoundError:
        pass
    out_dir.mkdir(parents=True)

    json_dir = exports_dir / "json"
    try:
        if not json_dir.is_dir():
            raise FileNotFoundError(f"missing {json_dir}")
        urls = collect_urls(json_dir)
    except OSError as error:
        return {"attempted": 0, "stored": 0, "failures": [], "scan_error": str(error)}

    deadline = clock() + TIME_BUDGET_SECONDS
    throttle = Throttle(PARALLELISM, clock=clock, sleep=sleep)
    with ThreadPoolExecutor(max_workers=PARALLELISM) as pool:
        reused = reuse_kept(urls, exports_dir.parent / "textimages-cache", out_dir, listing, pool)
        reasons = dict.fromkeys(reused)
        pending = [url for url in urls if url not in reused]
        for sweep, pause in enumerate((0, *SWEEP_PAUSE_SECONDS)):
            if sweep:
                if clock() + pause > deadline:
                    break
                print(f"textimages: another pass over {len(pending)} temporary failure(s)", flush=True)
                throttle.pause(pause, reduce_limit=False)
            results = pool.map(lambda url: fetch_one(url, out_dir, fetch, sleep, throttle, deadline), pending)
            for url, reason in zip(pending, results):
                # An image the budget kept from another attempt keeps the reason it last failed with.
                if url not in reasons or not (reason and reason.endswith(OUT_OF_TIME)):
                    reasons[url] = reason
            pending = [url for url in pending if isinstance(reasons[url], TransientReason)]
            if not pending:
                break
    failures = [{"url": url, "reason": str(reasons[url])} for url in urls if reasons[url]]
    report = {"attempted": len(urls), "stored": len(urls) - len(failures), "failures": failures}
    if reused:
        report["reused"] = len(reused)
    if pending:
        report["transient_failures"] = len(pending)
    return report


def main() -> int:
    workspace = Path(os.environ.get("GITHUB_WORKSPACE") or Path.cwd())
    exports = Path(os.environ.get("SEFARIA_EXPORT_PATH") or workspace / "exports")
    report_path = exports / "metadata" / "textimages_report.json"
    report_path.unlink(missing_ok=True)
    report = run(exports)
    try:
        report_path.parent.mkdir(exist_ok=True)
        atomic_write(report_path.parent, report_path, json.dumps(report, indent=2, sort_keys=True).encode("utf-8"))
    except OSError as error:
        print(f"::warning::could not write textimages report: {error}")
    if "scan_error" in report:
        print(f"::warning::could not scan textimages: {report['scan_error']}")
    print(f"textimages: attempted={report['attempted']} stored={report['stored']} failed={len(report['failures'])} "
          f"reused={report.get('reused', 0)}")
    for failure in report["failures"]:
        print(f"::warning::textimage not bundled ({failure['reason']}): {failure['url']}")
    transient = report.get("transient_failures", 0)
    if transient > MAX_TRANSIENT_FAILURES:
        print(f"::error::{transient} textimages still fail on temporary errors (limit {MAX_TRANSIENT_FAILURES}); "
              "stopping before the archive so no release is published without them. "
              "Re-run the export once textimages.sefaria.org answers again.")
        return 1
    if transient:
        print(f"textimages: {transient} temporary failure(s), within the limit of {MAX_TRANSIENT_FAILURES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

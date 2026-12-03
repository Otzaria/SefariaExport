"""04_download_small_dump.sh against a local fake of the GCS object.

aria2c is replaced by a stub that fetches with curl (same -o/URL contract), so
these tests exercise the script's own logic: generation pinning and
re-resolution, size/md5 verification, both archive layouts, the move into
mongo_dump_pkg/sefaria, provenance outside exports/, and cleanup on failure.
"""
import base64
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

import dump_provenance

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "04_download_small_dump.sh"

STUB_ARIA2C = """#!/usr/bin/env bash
set -euo pipefail
out=""; conns=""; url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2;;
    -x) conns="$2"; shift 2;;
    -s|-k) shift 2;;
    --*) shift;;
    *) url="$1"; shift;;
  esac
done
echo "$conns $url" >> "$ARIA2C_LOG"
exec curl -sSf -o "$out" "$url"
"""


def make_archive(layout="dump/sefaria", files=None):
    files = files or {"links.bson": os.urandom(300_000), "links.metadata.json": b'{"indexes":[]}',
                      "texts.bson": b"\x05\x00\x00\x00\x00" * 1000}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{layout}/{name}" if layout else name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        extra = tarfile.TarInfo("dump/admin/system.version.bson")
        extra.size = 3
        archive.addfile(extra, io.BytesIO(b"abc"))
    return buffer.getvalue(), files


class FakeGCS(http.server.ThreadingHTTPServer):
    """generations: {gen: bytes}; current: the generation an unpinned request sees."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.generations, self.current = {}, None
        self.advertised_md5 = None
        self.swap_after_first_get = None
        self.gets = 0


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _object(self):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        generation = query.get("generation", [self.server.current])[0]
        return generation, self.server.generations.get(generation)

    def _headers(self, generation, body):
        md5 = self.server.advertised_md5 or base64.b64encode(hashlib.md5(body).digest()).decode()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("x-goog-generation", generation)
        self.send_header("x-goog-metageneration", "1")
        self.send_header("x-goog-stored-content-encoding", "identity")
        self.send_header("x-goog-stored-content-length", str(len(body)))
        self.send_header("x-goog-hash", "crc32c=AAAAAA==")
        self.send_header("x-goog-hash", f"md5={md5}")
        self.send_header("ETag", f'"{hashlib.md5(body).hexdigest()}"')
        self.end_headers()

    def do_HEAD(self):
        generation, body = self._object()
        if body is None:
            self.send_response(403)
            self.end_headers()
            return
        self._headers(generation, body)

    def do_GET(self):
        self.server.gets += 1
        if self.server.swap_after_first_get and self.server.gets == 1:
            # The nightly job replaced the object (no versioning): the old
            # generation is gone before our first byte arrives.
            old = self.server.current
            self.server.current = self.server.swap_after_first_get
            del self.server.generations[old]
        generation, body = self._object()
        if body is None:
            self.send_response(403)
            self.end_headers()
            return
        self._headers(generation, body)
        self.wfile.write(body)


@unittest.skipUnless(shutil.which("curl") and shutil.which("gzip"), "needs curl and gzip")
class DownloadScriptTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeGCS()
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.work = Path(tempfile.mkdtemp(prefix="dump-test-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        stub_dir = self.work / "stub"
        stub_dir.mkdir()
        (stub_dir / "aria2c").write_text(STUB_ARIA2C)
        (stub_dir / "aria2c").chmod(0o755)
        self.env = dict(os.environ, PATH=f"{stub_dir}:{os.environ['PATH']}",
                        ARIA2C_LOG=str(self.work / "aria2c.log"),
                        SEFARIA_DUMP_URL=f"http://127.0.0.1:{self.server.server_address[1]}/dump_small.tar.gz",
                        SEFARIA_EXPORT_PATH=str(self.work / "exports"),
                        DUMP_RETRY_BASE_SECONDS="0")
        self.env.pop("SEFARIA_DUMP_GENERATION", None)

    def run_script(self, **env):
        return subprocess.run(["bash", str(SCRIPT)], cwd=self.work, env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=60)

    def leftovers(self):
        return sorted(p.name for p in self.work.iterdir()
                      if p.name not in ("stub", "aria2c.log", "output"))

    def assert_restored(self, files):
        target = self.work / "mongo_dump_pkg" / "sefaria"
        self.assertEqual(sorted(p.name for p in target.iterdir()), sorted(files))
        for name, data in files.items():
            self.assertEqual((target / name).read_bytes(), data)
        self.assertEqual(self.leftovers(), ["mongo_dump_pkg"])

    def test_both_archive_layouts_are_moved_into_place_with_provenance(self):
        for layout in ("dump/sefaria", "sefaria"):
            with self.subTest(layout=layout):
                shutil.rmtree(self.work / "mongo_dump_pkg", ignore_errors=True)
                body, files = make_archive(layout)
                self.server.generations = {"1700": body}
                self.server.current = "1700"
                result = self.run_script()
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assert_restored(files)
                provenance = json.loads((self.work / "output/provenance/dump.json").read_text())
                self.assertEqual(provenance["generation"], "1700")
                self.assertEqual(provenance["sha256"], hashlib.sha256(body).hexdigest())
                self.assertEqual(provenance["file_size"], len(body))
                self.assertTrue(provenance["verified"])
                self.assertEqual(provenance["verified_hashes"], ["md5"])
                self.assertFalse(provenance["crc32c_verified"])
                self.assertTrue(provenance["download_url"].endswith("?generation=1700"))
                log = (self.work / "aria2c.log").read_text().splitlines()
                self.assertEqual(log[-1].split()[0], "16")
                self.assertTrue(log[-1].endswith("?generation=1700"))

    def test_replaced_object_is_re_resolved_never_mixed(self):
        old, _ = make_archive()
        new, files = make_archive()
        self.server.generations = {"1": old, "2": new}
        self.server.current = "1"
        self.server.swap_after_first_get = "2"
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("re-resolving", result.stdout)
        self.assert_restored(files)
        provenance = json.loads((self.work / "output/provenance/dump.json").read_text())
        self.assertEqual(provenance["generation"], "2")
        self.assertEqual(provenance["sha256"], hashlib.sha256(new).hexdigest())

    def test_forced_generation_is_never_substituted(self):
        body, _ = make_archive()
        self.server.generations = {"5": body}
        self.server.current = "5"
        result = self.run_script(SEFARIA_DUMP_GENERATION="4")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.leftovers(), [])
        result = self.run_script(SEFARIA_DUMP_GENERATION="5")
        self.assertEqual(result.returncode, 0, result.stderr)

    def assert_fails_clean(self, **env):
        result = self.run_script(**env)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("partial files removed", result.stderr)
        self.assertEqual(self.leftovers(), [])
        return result

    def test_md5_mismatch_fails_and_cleans_up(self):
        body, _ = make_archive()
        self.server.generations = {"1": body}
        self.server.current = "1"
        self.server.advertised_md5 = base64.b64encode(b"\0" * 16).decode()
        result = self.assert_fails_clean()
        self.assertIn("dump verification failed", result.stderr)

    def test_corrupt_gzip_fails_and_cleans_up(self):
        body, _ = make_archive()
        corrupt = bytearray(body)
        corrupt[len(corrupt) // 2] ^= 0xFF  # md5 advertised for the corrupt bytes
        self.server.generations = {"1": bytes(corrupt)}
        self.server.current = "1"
        self.assert_fails_clean()

    def test_archive_without_sefaria_dir_fails_and_cleans_up(self):
        body, _ = make_archive(layout="other")
        self.server.generations = {"1": body}
        self.server.current = "1"
        result = self.assert_fails_clean()
        self.assertIn("'sefaria' folder not found", result.stdout + result.stderr)

    def test_provenance_inside_exports_is_refused(self):
        body, _ = make_archive()
        self.server.generations = {"1": body}
        self.server.current = "1"
        result = self.assert_fails_clean(DUMP_PROVENANCE_PATH=str(self.work / "exports/metadata/dump.json"))
        self.assertIn("refusing to write provenance inside the exports tree", result.stderr)


class ProvenanceUnitTests(unittest.TestCase):
    def test_generation_parameter_replaces_any_existing_one(self):
        self.assertEqual(
            dump_provenance.with_generation("https://h/b/o.tgz?generation=1&x=y", "22"),
            "https://h/b/o.tgz?x=y&generation=22")

    def test_unpinnable_and_transcoded_objects(self):
        meta = {"generation": None, "size": 10, "stored_content_encoding": "identity"}
        state = dump_provenance.resolve("https://h/o", head_fn=lambda url: dict(meta))
        self.assertFalse(state["pinned"])
        self.assertEqual(state["download_url"], "https://h/o")
        with self.assertRaisesRegex(RuntimeError, "identity"):
            dump_provenance.resolve("https://h/o", head_fn=lambda url: dict(
                meta, generation="1", stored_content_encoding="gzip"))
        with self.assertRaisesRegex(RuntimeError, "no object size"):
            dump_provenance.resolve("https://h/o", head_fn=lambda url: dict(meta, size=None))


if __name__ == "__main__":
    unittest.main()

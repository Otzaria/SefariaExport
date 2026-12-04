#!/usr/bin/env python3
"""Pin the Sefaria Mongo dump to one GCS object generation and prove the bytes.

Issue #8, E01.  `dump_small.tar.gz` is replaced in place every night.  aria2c
fetches it as 16 parallel byte ranges; if the object were replaced mid-download
those ranges could come from two different generations and still add up to a
plausible size.  So:

  resolve  HEAD the object once and pin its generation: every range request
           then names `?generation=N`, which GCS serves from exactly that
           generation or refuses (verified 2026-12-03: a pinned HEAD/range
           returns the same x-goog-generation; a non-existent generation is a
           403), never a mix.  SEFARIA_DUMP_GENERATION forces one generation
           (benchmark legs must restore the same bytes).
  verify   size == x-goog-stored-content-length, md5 == x-goog-hash md5
           (present for this non-composite object), crc32c when a crc32c
           module is importable (none is in the image; recorded as unverified),
           plus a sha256 for the provenance record.  The gzip trailer CRC is
           checked independently by the extraction itself.

The provenance JSON goes to output/provenance/ — never under exports/, which
is hashed into the release manifest.  Standard library only: this runs before
the pipeline's pip install.
"""
import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "https://storage.googleapis.com/sefaria-mongo-backup/dump_small.tar.gz"
CHUNK = 8 * 1024 * 1024


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def with_generation(url: str, generation: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query) if k != "generation"]
    query.append(("generation", generation))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def parse_headers(headers) -> dict:
    """GCS object metadata from HEAD response headers (an email.message.Message)."""
    hashes = {}
    for value in headers.get_all("x-goog-hash") or []:
        for item in value.split(","):
            name, _, digest = item.strip().partition("=")
            if name and digest:
                hashes[name.strip().lower()] = digest.strip()
    size = headers.get("x-goog-stored-content-length") or headers.get("Content-Length")
    return {
        "generation": headers.get("x-goog-generation"),
        "metageneration": headers.get("x-goog-metageneration"),
        "etag": (headers.get("ETag") or "").strip('"') or None,
        "size": int(size) if size and size.isdigit() else None,
        "content_length": headers.get("Content-Length"),
        "stored_content_encoding": headers.get("x-goog-stored-content-encoding"),
        "last_modified": headers.get("Last-Modified"),
        "md5_base64": hashes.get("md5"),
        "crc32c_base64": hashes.get("crc32c"),
    }


def head(url: str, timeout: float = 30.0):
    request = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": "sefaria-export-dump-provenance"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return parse_headers(response.headers)


def resolve(url, forced_generation=None, head_fn=head) -> dict:
    """Metadata of one object generation plus the URL that names it.

    Raises RuntimeError when a forced generation is not what GCS serves, or
    when the object metadata would make the downloaded size unverifiable.
    """
    target = with_generation(url, forced_generation) if forced_generation else url
    meta = head_fn(target)
    generation = meta.get("generation")
    if forced_generation and generation != str(forced_generation):
        raise RuntimeError(
            f"GCS served generation {generation!r} for pinned generation {forced_generation!r}")
    if meta.get("stored_content_encoding") not in (None, "identity"):
        # Decompressive transcoding would make Content-Length lie about the bytes.
        raise RuntimeError(
            f"stored content-encoding {meta['stored_content_encoding']!r} is not 'identity'")
    if not meta.get("size"):
        raise RuntimeError("no object size in the HEAD response; cannot verify the download")
    pinned = bool(generation and generation.isdigit())
    return dict(meta, url=url,
                download_url=with_generation(url, generation) if pinned else url,
                pinned=pinned, resolved_at=now())


def _hash_file(path, algorithms):
    """One sequential read feeding every digest.  The shell script runs this
    alongside the extraction, which takes far longer, so it costs no wall time."""
    hashers = {name: hashlib.new(name) for name in algorithms}
    try:
        import google_crc32c  # not in the image; optional
        hashers["crc32c"] = google_crc32c.Checksum()
    except ImportError:
        pass
    size = 0
    with open(path, "rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            size += len(block)
            for hasher in hashers.values():
                hasher.update(block)
    return size, {name: hasher.digest() for name, hasher in hashers.items()}


def verify(state: dict, path: str) -> dict:
    started = time.monotonic()
    size, digests = _hash_file(path, ("md5", "sha256"))
    checks = {"size": size == state["size"]}
    if state.get("md5_base64"):
        checks["md5"] = base64.b64encode(digests["md5"]).decode() == state["md5_base64"]
    if state.get("crc32c_base64") and "crc32c" in digests:
        checks["crc32c"] = base64.b64encode(digests["crc32c"]).decode() == state["crc32c_base64"]
    result = dict(state)
    result.update(
        file_size=size,
        md5_base64_actual=base64.b64encode(digests["md5"]).decode(),
        sha256=digests["sha256"].hex(),
        checks=checks,
        verified=all(checks.values()),
        verified_hashes=sorted(name for name, ok in checks.items() if ok and name != "size"),
        crc32c_verified="crc32c" in checks,
        verify_seconds=round(time.monotonic() - started, 3),
        verified_at=now(),
    )
    return result


def refuse_inside_exports(out_path: str) -> None:
    exports = os.environ.get("SEFARIA_EXPORT_PATH")
    if not exports:
        return
    exports = os.path.realpath(exports)
    target = os.path.realpath(out_path)
    if os.path.commonpath([exports, target]) == exports:
        raise SystemExit(f"❌ refusing to write provenance inside the exports tree: {target}")


def write_json(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("resolve", help="HEAD the object; write state; print the pinned URL")
    r.add_argument("--url", default=DEFAULT_URL)
    r.add_argument("--generation", default=os.environ.get("SEFARIA_DUMP_GENERATION") or None)
    r.add_argument("--state", required=True)
    v = sub.add_parser("verify", help="check the file against the state; write provenance")
    v.add_argument("--state", required=True)
    v.add_argument("--file", required=True)
    v.add_argument("--out", required=True)
    v.add_argument("--download-seconds", type=float)
    args = parser.parse_args(argv)

    if args.command == "resolve":
        try:
            state = resolve(args.url, args.generation)
        except (OSError, urllib.error.URLError, RuntimeError) as error:
            print(f"❌ cannot resolve {args.url}: {error}", file=sys.stderr)
            return 1
        write_json(args.state, state)
        print(f"ℹ️  dump generation={state['generation']} size={state['size']} "
              f"md5={state['md5_base64']} pinned={state['pinned']}", file=sys.stderr)
        print(state["download_url"])
        return 0

    refuse_inside_exports(args.out)
    with open(args.state, encoding="utf-8") as handle:
        state = json.load(handle)
    if args.download_seconds is not None:
        state["download_seconds"] = round(args.download_seconds, 3)
    result = verify(state, args.file)
    write_json(args.out, result)
    if not result["verified"]:
        print(f"❌ dump verification failed: {result['checks']} "
              f"(expected size {state['size']}, got {result['file_size']}; "
              f"md5 expected {state.get('md5_base64')}, got {result['md5_base64_actual']})",
              file=sys.stderr)
        return 1
    if not result["verified_hashes"]:
        print("⚠️  GCS published no hash this image can check; only the size and the "
              "gzip trailer CRC vouch for the dump bytes.", file=sys.stderr)
    print(f"✅ dump verified: generation={result['generation']} size={result['file_size']} "
          f"hashes={','.join(result['verified_hashes']) or 'none'} sha256={result['sha256']} "
          f"in {result['verify_seconds']:.1f}s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

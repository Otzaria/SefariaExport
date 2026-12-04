#!/usr/bin/env python3
"""`sha256sum`-style listing with one deliberate normalisation.

Upstream writes merged.json's `versions` in `set` iteration order, which
changes between processes (issue #8, E13); the exporter now fixes that order.
To compare a candidate against a baseline that still has the random order,
only the raw elements of its top-level `versions` array are sorted. Every
other byte is kept, including whitespace, key order, escapes and line endings.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys

JSON_SPACE = re.compile(r"[ \t\r\n]*")


def unique_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key: {key!r}")
        out[key] = value
    return out


def normalize_versions(data: bytes) -> bytes:
    """Permute array elements verbatim, preserving the separators in each slot.

    Validate the whole document first. Then use JSONDecoder's token boundaries
    to find the top-level array and its elements; text containing brackets or
    a nested `versions` field cannot be mistaken for the field being changed.
    Sorting raw element tokens also preserves their own formatting and escapes.
    """
    text = data.decode("utf-8")
    decoder = json.JSONDecoder(object_pairs_hook=unique_object)
    doc = decoder.decode(text)
    if not isinstance(doc, dict) or not isinstance(doc.get("versions"), list):
        return data
    count = len(doc["versions"])
    del doc
    if count < 2:
        return data

    def skip(offset):
        return JSON_SPACE.match(text, offset).end()

    offset = skip(skip(0) + 1)  # opening object brace
    while True:  # the validated object contains exactly one `versions` field
        key, end = decoder.raw_decode(text, offset)
        start = skip(skip(end) + 1)  # colon
        value, end = decoder.raw_decode(text, start)
        del value
        if key == "versions":
            break
        offset = skip(skip(end) + 1)  # comma

    spans = []
    offset = skip(start + 1)  # opening array bracket
    for index in range(count):
        value, end = decoder.raw_decode(text, offset)
        del value
        spans.append((offset, end))
        if index + 1 < count:
            offset = skip(skip(end) + 1)  # comma between elements

    pieces = []
    offset = 0
    for (start, end), element in zip(spans, sorted(text[a:b] for a, b in spans)):
        pieces.extend((text[offset:start], element))
        offset = end
    pieces.append(text[offset:])
    return "".join(pieces).encode("utf-8")


def file_digest(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalized_digest(path: str) -> str:
    if os.path.basename(path) != "merged.json":
        return file_digest(path)
    with open(path, "rb") as handle:
        normalized = normalize_versions(handle.read())
    return "merged-normalized:" + hashlib.sha256(normalized).hexdigest()


def main(argv=None) -> int:
    root = (argv or sys.argv[1:])[0]
    names = []
    for directory, _dirs, files in os.walk(root):
        for name in files:
            names.append(os.path.relpath(os.path.join(directory, name), root))
    for name in sorted(names, key=os.fsencode):
        print(f"{normalized_digest(os.path.join(root, name))}  ./{name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

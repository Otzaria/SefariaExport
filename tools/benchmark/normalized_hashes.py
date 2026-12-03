#!/usr/bin/env python3
"""`sha256sum`-style listing with one deliberate normalisation.

Upstream writes merged.json's `versions` in `set` iteration order, which
changes between processes (issue #8, E13); the exporter now fixes that order.
To compare a candidate against a baseline that still has the random order,
every merged.json is hashed with its `versions` list sorted and the document
re-serialised canonically.  Every other file is hashed byte for byte, so any
other difference — including any other change inside merged.json — still shows.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys


def file_digest(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalized_digest(path: str) -> str:
    if os.path.basename(path) != "merged.json":
        return file_digest(path)
    with open(path, encoding="utf-8") as handle:
        doc = json.load(handle)
    if isinstance(doc, dict) and isinstance(doc.get("versions"), list):
        doc["versions"] = sorted(doc["versions"], key=lambda v: json.dumps(v, ensure_ascii=False))
    canonical = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "merged-normalized:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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

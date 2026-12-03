#!/usr/bin/env python3
"""Per-stage wall times from a timestamped exporter log.

Input is `docker compose logs --timestamps --no-log-prefix exporter`: every line
starts with an RFC 3339 timestamp written by Docker when the line was emitted.
Each stage is the span between the first line matching its start pattern and
the first later line matching its end pattern.  The patterns accept the
markers of both the current pipeline and the one before issue #8, so a
baseline (master) and a candidate run are measured with the same ruler.

The result is a JSON object `{stage: seconds | null}`; a stage whose markers
are missing is null rather than a guess.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone

TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z\s?(.*)$")

# (stage, start pattern, end pattern).  Ordered as the pipeline runs.
STAGES = (
    ("dump_download_extract", r"Starting export pipeline", r"Sefaria-Project at [0-9a-f]{40}|Cloning Sefaria-Project|Updating existing Sefaria-Project"),
    ("runtime_setup", r"Sefaria-Project at [0-9a-f]{40}", r"Preparing to restore MongoDB dump"),
    ("mongorestore", r"Preparing to restore MongoDB dump", r"Data restore completed"),
    ("indexes", r"Data restore completed", r"Links export plan verified"),
    ("pre_export_gap", r"Links export plan verified", r"Running authors export"),
    ("authors", r"Running authors export", r"authors export: \d+"),
    ("merged", r"Running merged export", r"merged export done"),
    ("versions", r"Running versions export", r"versions export done"),
    ("links", r"Running export_links", r"links export done"),
    ("schemas", r"Running export_schemas", r"export_schemas completed"),
    ("toc", r"Running export_toc", r"export_toc completed"),
    ("post_export", r"export_toc completed", r"Hashing files under"),
    ("manifest_titles", r"Hashing files under", r"titles\.json written"),
    ("drop_db", r"titles\.json written", r"DB '[^']+' dropped"),
    ("textimages", r"DB '[^']+' dropped", r"textimages: attempted="),
    ("compress", r"Compressing \d+ files", r"Archive created:"),
    ("container_total", r"=== Sefaria Export Pipeline ===", r"=== Export complete! ==="),
)


def parse_ts(stamp: str, frac: str | None) -> float:
    base = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    micros = float("0." + frac) if frac else 0.0
    return base.timestamp() + micros


def read_lines(path: str) -> list[tuple[float, str]]:
    out = []
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            match = TS_RE.match(raw.rstrip("\n"))
            if match:
                out.append((parse_ts(match.group(1), match.group(2)), match.group(3)))
    return out


def stage_times(lines: list[tuple[float, str]]) -> dict:
    result = {}
    for name, start_pat, end_pat in STAGES:
        start_re, end_re = re.compile(start_pat), re.compile(end_pat)
        start_index = next((i for i, (_, text) in enumerate(lines) if start_re.search(text)), None)
        if start_index is None:
            result[name] = None
            continue
        end_index = next(
            (i for i in range(start_index + 1, len(lines)) if end_re.search(lines[i][1])), None
        )
        result[name] = (
            None if end_index is None
            else round(lines[end_index][0] - lines[start_index][0], 1)
        )
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("log")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    times = stage_times(read_lines(args.log))
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(times, handle, indent=2)
        handle.write("\n")
    for name, seconds in times.items():
        print(f"{name:24s} {'-' if seconds is None else f'{seconds:8.1f}s'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

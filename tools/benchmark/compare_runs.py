#!/usr/bin/env python3
"""Compare two export benchmark legs: identical inputs, identical outputs, times.

Each leg directory holds what export-benchmark.yml collected on its runner:

  identity.json      the inputs that must match for a fair comparison
                     (dump generation seen before and after the run,
                     Sefaria-Project SHA, exporter SHA, leg name)
  tree.sha256        `sha256sum` of every file under exports/ (relative paths)
  tree.normalized.sha256  the same with merged.json `versions` order normalised
                     (tools/benchmark/normalized_hashes.py)
  archive.sha256     the same, for the files extracted back out of the archive
  archive_bytes      total size of the archive (all parts)
  stages.json        per-stage wall seconds (tools/benchmark/stage_times.py)

The verdict is strict.  All candidate legs (same commit, different knobs and
runners) must be byte-identical to each other — that is the determinism check.
Against the baseline, any file that exists on one side only, or differs after
normalising merged.json's `versions` order (random upstream, fixed by the
candidate), fails the comparison — except under textimages/ and
metadata/textimages_report.json, which are fetched live from Sefaria's image
host and are reported separately (they can legitimately change between two
fetches minutes apart).  Each leg's archive must also extract to exactly its
own exports tree.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

LIVE_PREFIXES = ("textimages/", "metadata/textimages_report.json")


def load_hashes(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, name = line.split(None, 1)
        name = name.lstrip("*")
        if name.startswith("./"):
            name = name[2:]
        out[name] = digest
    return out


def is_live(name: str) -> bool:
    return name.startswith(LIVE_PREFIXES)


def diff_trees(a: dict, b: dict) -> dict:
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    changed = sorted(n for n in set(a) & set(b) if a[n] != b[n])
    split = lambda names: ([n for n in names if not is_live(n)], [n for n in names if is_live(n)])
    return {
        "only_baseline": split(only_a),
        "only_candidate": split(only_b),
        "changed": split(changed),
    }


def list_differences(d: dict, limit: int = 50) -> list[str]:
    out = []
    for label, (strict, _soft) in d.items():
        for name in strict[:limit]:
            out.append(f"- {label}: `{name}`")
        if len(strict) > limit:
            out.append(f"- {label}: … and {len(strict) - limit} more")
    out.append("")
    return out


def fmt_seconds(value) -> str:
    if value is None:
        return "–"
    minutes, seconds = divmod(int(round(value)), 60)
    return f"{minutes}:{seconds:02d}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidates", type=Path, nargs="+")
    parser.add_argument("--summary", type=Path, required=True)
    args = parser.parse_args(argv)

    legs = [args.baseline, *args.candidates]
    identity = {leg: json.loads((leg / "identity.json").read_text()) for leg in legs}
    stages = {leg: json.loads((leg / "stages.json").read_text()) for leg in legs}
    trees = {leg: load_hashes(leg / "tree.sha256") for leg in legs}
    archives = {leg: load_hashes(leg / "archive.sha256") for leg in legs}
    sizes = {leg: int((leg / "archive_bytes").read_text().strip()) for leg in legs}

    lines = ["# Export benchmark", ""]
    failed = False

    lines += ["## Inputs", "", "| leg | exporter | Sefaria-Project | dump generation (start → end) |", "|---|---|---|---|"]
    generations = set()
    sefaria = set()
    for leg in legs:
        ident = identity[leg]
        generations.update({ident.get("dump_generation_start"), ident.get("dump_generation_end")})
        sefaria.add(ident.get("sefaria_project_sha"))
        lines.append(
            f"| {ident.get('leg')} | `{str(ident.get('exporter_sha'))[:12]}` "
            f"| `{str(ident.get('sefaria_project_sha'))[:12]}` "
            f"| {ident.get('dump_generation_start')} → {ident.get('dump_generation_end')} |"
        )
    same_inputs = len(generations) == 1 and None not in generations and len(sefaria) == 1 and None not in sefaria
    lines += ["", ("✅ all legs used the same dump generation and Sefaria-Project commit"
                   if same_inputs else
                   "❌ legs did NOT see identical inputs — output differences are not attributable")]
    failed |= not same_inputs

    lines += ["", "## Archive round trip", ""]
    for leg in legs:
        d = diff_trees(trees[leg], archives[leg])
        problems = sum(len(x[0]) + len(x[1]) for x in d.values())
        ok = problems == 0
        failed |= not ok
        lines.append(f"- {identity[leg].get('leg')}: {'✅' if ok else '❌'} archive extracts to "
                     f"{len(archives[leg])} files, exports tree has {len(trees[leg])}"
                     + ("" if ok else f" — {problems} mismatching paths"))

    lines += ["", "## Determinism: every candidate leg byte-identical", ""]
    first = args.candidates[0]
    for leg in args.candidates[1:]:
        d = diff_trees(trees[first], trees[leg])
        hard = sum(len(x[0]) for x in d.values())
        live = sum(len(x[1]) for x in d.values())
        failed |= hard > 0
        lines.append(f"### {identity[leg].get('leg')} vs {identity[first].get('leg')}: "
                     + ("✅ byte-identical" if hard == 0 else f"❌ {hard} differing paths")
                     + (f" (live textimages differences: {live})" if live else ""))
        lines += list_differences(d)

    lines += ["", "## Output equality vs baseline (merged.json `versions` order normalised)", ""]
    normalized = {leg: load_hashes(leg / "tree.normalized.sha256") for leg in legs}
    for leg in args.candidates:
        d = diff_trees(normalized[args.baseline], normalized[leg])
        raw = diff_trees(trees[args.baseline], trees[leg])
        hard = sum(len(x[0]) for x in d.values())
        live = sum(len(x[1]) for x in d.values())
        reordered = sum(len(x[0]) for x in raw.values()) - hard
        failed |= hard > 0
        lines.append(f"### {identity[leg].get('leg')}: "
                     + ("✅ identical" if hard == 0 else f"❌ {hard} differing paths")
                     + f" — {reordered} merged.json differ only in `versions` order"
                     + (f" (live textimages differences: {live})" if live else ""))
        lines += list_differences(d)

    lines += ["## Archive size", "", "| leg | bytes | Δ vs baseline |", "|---|---:|---:|"]
    base_size = sizes[args.baseline]
    for leg in legs:
        delta = (sizes[leg] - base_size) * 100.0 / base_size if base_size else 0.0
        lines.append(f"| {identity[leg].get('leg')} | {sizes[leg]:,} | {delta:+.2f}% |")

    names = list(stages[args.baseline])
    for leg in args.candidates:
        names += [n for n in stages[leg] if n not in names]
    header = "| stage | " + " | ".join(identity[leg].get("leg") for leg in legs) + " |"
    lines += ["", "## Stage wall times (m:ss)", "", header, "|---|" + "---:|" * len(legs)]
    for name in names:
        lines.append(f"| {name} | " + " | ".join(fmt_seconds(stages[leg].get(name)) for leg in legs) + " |")
    for leg in legs:
        job = identity[leg].get("job_seconds")
        if job is not None:
            stages[leg]["job"] = job
    lines.append("| **job (until outputs collected)** | " + " | ".join(
        fmt_seconds(identity[leg].get("job_seconds")) for leg in legs) + " |")

    lines += ["", f"**Verdict: {'❌ FAILED' if failed else '✅ passed'}**", ""]
    args.summary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

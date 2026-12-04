"""Load the pre-issue-#8 implementation of a script for differential tests.

The performance work for issue #8 must not change any output byte, so the
tests run the implementation from BASELINE_COMMIT (the last commit before that
work) next to the current one on the same inputs and compare the results.
Run `python3 issue8_baseline.py` before the tests to fetch the pinned commit
when a shallow checkout lacks it. Missing baseline files fail the tests.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
BASELINE_COMMIT = "1e8c73080cca22a3eb0464c21203353905ec6d64"


def ensure_baseline() -> None:
    present = subprocess.run(
        ["git", "cat-file", "-e", f"{BASELINE_COMMIT}^{{commit}}"],
        cwd=REPO, capture_output=True,
    )
    if present.returncode:
        subprocess.run(
            ["git", "fetch", "--no-tags", "--depth=1", "origin", BASELINE_COMMIT],
            cwd=REPO, check=True,
        )


def baseline_source(name: str) -> bytes:
    try:
        completed = subprocess.run(
            ["git", "show", f"{BASELINE_COMMIT}:{name}"],
            cwd=REPO,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(
            f"Cannot load pinned baseline {BASELINE_COMMIT}:{name}; "
            "run `python3 issue8_baseline.py` before the tests."
        ) from exc
    return completed.stdout


def write_baseline(name: str, directory: Path) -> Path:
    source = baseline_source(name)
    target = directory / name
    target.write_bytes(source)
    target.chmod(0o755)
    return target


def load_baseline_module(name: str, module_name: str, directory: Path):
    """Import BASELINE_COMMIT:<name> as <module_name>; fail when unavailable."""
    path = write_baseline(name, directory)
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    ensure_baseline()

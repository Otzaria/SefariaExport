"""Load the pre-issue-#8 implementation of a script for differential tests.

The performance work for issue #8 must not change any output byte, so the
tests run the implementation from BASELINE_COMMIT (the last commit before that
work) next to the current one on the same inputs and compare the results.
CI checks out with fetch-depth 1, where the baseline object is absent; the
differential tests then skip instead of silently comparing the new code with
itself.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
BASELINE_COMMIT = "1e8c730"


def baseline_source(name: str) -> bytes | None:
    try:
        completed = subprocess.run(
            ["git", "show", f"{BASELINE_COMMIT}:{name}"],
            cwd=REPO,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return completed.stdout


def write_baseline(name: str, directory: Path) -> Path | None:
    source = baseline_source(name)
    if source is None:
        return None
    target = directory / name
    target.write_bytes(source)
    target.chmod(0o755)
    return target


def load_baseline_module(name: str, module_name: str, directory: Path):
    """Import BASELINE_COMMIT:<name> as <module_name>; None when unavailable."""
    path = write_baseline(name, directory)
    if path is None:
        return None
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module

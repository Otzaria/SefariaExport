#!/usr/bin/env python3
"""Write output/provenance/environment.json: what this export ran on (E01).

`release_metadata.json` names the SefariaExport commit and nothing else, so two
runs could not be compared byte for byte without guessing whether the upstream
checkout, the image, mongod, the Python packages or a policy knob had moved in
between.  This records them as a sidecar next to the release — never inside
release_metadata.json, whose schema rejects extra keys, and never under
exports/, which is hashed into the manifest.

Every probe is best effort and records its own error: a missing `zstd -V` must
not fail an export, it must show up as "unknown" in the record.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "sefaria-export-environment/1"
BAKED_REF_FILE = Path(os.environ.get("SEFARIA_BAKED_REF_FILE", "/opt/sefaria-build/ref/SEFARIA_PROJECT_REF"))
BAKED_REQUIREMENTS_NAME = ".sefaria-requirements.txt"

# Names that shape what is exported or how; recorded with their values.  The
# secret filter below wins over this list.
POLICY_ENV = re.compile(
    r"^(SEFARIA_|EXPORT_|RESTORE_|ENABLE_|KEEP_|ZSTD_|ARCHIVE_|TEXTIMAGES_|LINKS_|MONGO_|MONGORESTORE_|DUMP_|PERF_|PIP_|"
    r"DJANGO_SETTINGS_MODULE$|TZ$|TS_STAMP$|PYTHONHASHSEED$|PYTHONUNBUFFERED$|VIRTUAL_ENV$|TOOLS_VER$)"
)
SECRET_ENV = re.compile(r"(TOKEN|PASSWORD|PASSWD|SECRET|CREDENTIAL|PRIVATE|(^|_)KEY($|_)|(^|_)AUTH($|_))", re.IGNORECASE)


def _workspace() -> Path:
    return Path(os.environ.get("GITHUB_WORKSPACE") or os.getcwd())


def _under_exports(path: Path) -> bool:
    target = Path(os.path.realpath(path))
    roots = [os.environ.get("SEFARIA_EXPORT_PATH"), os.environ.get("SEFARIA_EXPORT_BASE"),
             str(_workspace() / "exports")]
    for root in filter(None, roots):
        real_root = Path(os.path.realpath(root))
        if target == real_root or real_root in target.parents:
            return True
    return False


def _run(argv: list[str], first_line: bool = True) -> dict:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"error": str(error)}
    text = (result.stdout or result.stderr).strip()
    if first_line:
        text = text.splitlines()[0] if text else ""
    out = {"output": text}
    if result.returncode:
        out["exit_status"] = result.returncode
    return out


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _mongod() -> dict:
    try:
        from pymongo import MongoClient
    except Exception as error:  # pymongo comes from Sefaria's requirements
        return {"error": f"pymongo unavailable: {error}"}
    try:
        client = MongoClient(os.environ.get("MONGO_HOST", "127.0.0.1"),
                             int(os.environ.get("MONGO_PORT", "27017")),
                             serverSelectionTimeoutMS=int(os.environ.get("PROVENANCE_MONGO_TIMEOUT_MS", "5000")))
        info = client.admin.command("buildInfo")
        client.close()
    except Exception as error:
        return {"error": str(error)}
    keep = ("version", "gitVersion", "allocator", "javascriptEngine", "modules", "bits", "debug",
            "storageEngines")
    out = {key: info.get(key) for key in keep if key in info}
    if isinstance(info.get("openssl"), dict):
        out["openssl"] = info["openssl"].get("running")
    return out


def _pip_freeze(out_dir: Path) -> dict:
    try:
        result = subprocess.run([sys.executable, "-m", "pip", "freeze", "--all"],
                                capture_output=True, text=True, timeout=120, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        return {"error": str(error)}
    lines = sorted((line for line in result.stdout.splitlines() if line.strip()), key=str.lower)
    text = "\n".join(lines) + "\n"
    (out_dir / "pip-freeze.txt").write_text(text, encoding="utf-8")
    return {"file": "pip-freeze.txt", "packages": len(lines),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def _os_release() -> str | None:
    text = _read_text(Path("/etc/os-release")) or ""
    match = re.search(r'^PRETTY_NAME="?([^"\n]*)"?', text, re.MULTILINE)
    return match.group(1) if match else None


def _cpu_model() -> str | None:
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                key, _, value = line.partition(":")
                if key.strip() == "model name":
                    return value.strip()
    except OSError:
        pass
    return platform.processor() or None


def collect(out_dir: Path) -> dict:
    workspace = _workspace()
    build_inputs = None
    build_inputs_path = out_dir / "build_inputs.json"
    if build_inputs_path.is_file():
        try:
            build_inputs = json.loads(build_inputs_path.read_text(encoding="utf-8"))
        except ValueError as error:
            build_inputs = {"error": f"unreadable: {error}"}
    inputs = build_inputs if isinstance(build_inputs, dict) else {}

    sefaria_dir = workspace / "Sefaria-Project"
    venv = os.environ.get("VIRTUAL_ENV")
    baked_requirements = Path(venv) / BAKED_REQUIREMENTS_NAME if venv else None
    runtime_sha = _sha256(sefaria_dir / "requirements.txt")
    baked_sha = _sha256(baked_requirements) if baked_requirements else None
    checked_out = _read_text(workspace / "Sefaria-Project.sha")
    requested = os.environ.get("SEFARIA_PROJECT_REF") or _read_text(BAKED_REF_FILE)

    policy = {key: value for key, value in sorted(os.environ.items())
              if POLICY_ENV.match(key) and not SECRET_ENV.search(key)}

    return {
        "schema": SCHEMA,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "exporter": {
            "commit": os.environ.get("EXPORTER_COMMIT") or inputs.get("exporter_commit"),
        },
        "image": {
            "id": os.environ.get("EXPORTER_IMAGE_ID") or inputs.get("image_id"),
            "digest": os.environ.get("EXPORTER_IMAGE_DIGEST") or inputs.get("image_digest"),
            "base_image": os.environ.get("EXPORTER_BASE_IMAGE") or inputs.get("base_image"),
        },
        "build_inputs": build_inputs,
        "sefaria_project": {
            "requested_ref": requested,
            "baked_ref": _read_text(BAKED_REF_FILE),
            "checked_out_sha": checked_out,
            "checkout_matches_request": (checked_out == requested) if (checked_out and requested) else None,
            "requirements_sha256": runtime_sha,
            "baked_requirements_sha256": baked_sha,
            # True: the image's venv was installed from these exact bytes and
            # step 07 skipped pip.  False/None: step 07 installed at runtime.
            "baked_requirements_used": (runtime_sha == baked_sha) if (runtime_sha and baked_sha) else False,
        },
        "mongod": _mongod(),
        "tools": {
            "python": sys.version.split()[0],
            "python_executable": sys.executable,
            "pip": _run([sys.executable, "-m", "pip", "--version"]),
            "mongorestore": _run(["mongorestore", "--version"]),
            "zstd": _run(["zstd", "-V"]),
            "tar": _run(["tar", "--version"]),
            "git": _run(["git", "--version"]),
            "aria2c": _run(["aria2c", "--version"]),
        },
        "system": {
            "os": _os_release(),
            "kernel": platform.release(),
            "machine": platform.machine(),
            "nproc": os.cpu_count(),
            # GitHub's 4-vCPU runners are not one machine type: the export
            # benchmark measured the same zstd step at 1,798-3,183 CPU-seconds
            # on identical input, so wall times only compare with this known.
            "cpu_model": _cpu_model(),
        },
        "python_packages": _pip_freeze(out_dir),
        "policy_env": policy,
    }


def main() -> int:
    out_dir = Path(os.environ.get("PROVENANCE_DIR") or _workspace() / "output" / "provenance")
    if _under_exports(out_dir):
        print(f"❌ refusing PROVENANCE_DIR={out_dir}: it is inside the exports tree", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)
    record = collect(out_dir)
    target = out_dir / "environment.json"
    tmp = out_dir / "environment.json.tmp"
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    sefaria = record["sefaria_project"]
    print(f"🧾 environment recorded: {target} — Sefaria-Project {sefaria['checked_out_sha']}, "
          f"mongod {record['mongod'].get('version', 'unknown')}, "
          f"{record['python_packages'].get('packages', '?')} Python packages "
          f"(baked venv used: {sefaria['baked_requirements_used']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

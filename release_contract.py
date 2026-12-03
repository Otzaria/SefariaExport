#!/usr/bin/env python3
"""Build and validate the immutable Sefaria release contract.

The metadata is deliberately small and canonical.  It describes every byte a
downstream consumer needs and, unlike GitHub's mutable "latest" pointer, can be
verified without trusting release ordering.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import BinaryIO, Iterable


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TAG_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]+-[0-9]+$")


class ContractError(ValueError):
    """Raised when release metadata is incomplete or internally inconsistent."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ReadOnce:
    """Facts about file bytes measured once within a single command.

    `build` read every archive part three times and `validate --asset-dir`
    twice.  Measured locally on a 1,003,596,125-byte single-part archive:
    build 4.2-4.5 s -> 1.0-1.3 s, validate 2.5 s -> 1.0 s.  Within one command
    each file is now read once and the digests computed from that read serve
    every later check of the same command.  A record never outlives the
    command, so no digest is ever reused across commands; every regular-file
    and symlink check still runs at each use.  Keys are absolute paths, so a
    different path is always read rather than assumed equal.
    """

    def __init__(self) -> None:
        self.files: dict[str, dict] = {}
        self.contents: dict[str, bytes] = {}
        self.archives: dict[tuple[str, ...], dict] = {}

    @staticmethod
    def key(path: Path) -> str:
        return os.path.abspath(path)


def combined_descriptor(paths: Iterable[Path], reads: ReadOnce | None = None) -> dict:
    parts = sorted(paths, key=lambda path: os.fsencode(path.name))
    if not parts:
        raise ContractError("archive.parts must be non-empty")
    if len({path.name for path in parts}) != len(parts):
        raise ContractError("archive part names must be unique")

    combined = _combined_hasher(len(parts))
    descriptors = []
    total_size = 0
    for path in parts:
        if not path.is_file() or path.is_symlink():
            raise ContractError(f"archive part is not a regular file: {path}")
        size, part_sha256, stat_size = _stream_part(path, combined)
        descriptors.append({"name": path.name, "size": size, "sha256": part_sha256})
        total_size += size
        if reads is not None:
            reads.files[ReadOnce.key(path)] = {"name": path.name, "size": stat_size, "sha256": part_sha256}
    result = {"sha256": _combined_hexdigest(combined, descriptors), "size": total_size, "parts": descriptors}
    if reads is not None:
        reads.archives[tuple(ReadOnce.key(path) for path in parts)] = result
    return result


def _combined_hasher(part_count: int):
    # A single-part archive's stream IS that part, so its combined SHA-256 is
    # the part's own digest: hashing the same bytes twice would only cost time.
    # The weekly archive is one unsplit part (1,003,596,125 bytes on
    # 2026-12-03; 18_split_archive.sh splits only above 1.9 GB).
    return hashlib.sha256() if part_count > 1 else None


def _combined_hexdigest(combined, descriptors: list[dict]) -> str:
    return combined.hexdigest() if combined is not None else descriptors[0]["sha256"]


def _stream_part(path: Path, combined) -> tuple[int, str, int]:
    """One read of an archive part: (bytes read, its sha256, its stat size)."""
    part_hash = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        stat_size = os.fstat(handle.fileno()).st_size
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            if combined is not None:
                combined.update(chunk)
            part_hash.update(chunk)
            size += len(chunk)
    return size, part_hash.hexdigest(), stat_size


def file_descriptor(path: Path, reads: ReadOnce | None = None) -> dict:
    if not path.is_file() or path.is_symlink():
        raise ContractError(f"required release file is not a regular file: {path}")
    if reads is None:
        return {"name": path.name, "size": path.stat().st_size, "sha256": sha256_file(path)}
    key = ReadOnce.key(path)
    if key not in reads.files:
        if key in reads.contents:
            data = reads.contents[key]
            reads.files[key] = {"name": path.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        else:
            reads.files[key] = {"name": path.name, "size": path.stat().st_size, "sha256": sha256_file(path)}
    return dict(reads.files[key])


def read_bytes_once(path: Path, reads: ReadOnce | None = None) -> bytes:
    key = ReadOnce.key(path)
    if reads is not None and key in reads.contents:
        return reads.contents[key]
    try:
        with path.open("rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise ContractError(f"cannot read JSON {path}: {exc}") from exc
    if reads is not None:
        reads.contents[key] = data
    return data


def canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _reject_duplicate_hook(path: Path):
    def reject_duplicate(pairs: list[tuple[str, object]]) -> dict:
        out = {}
        for key, value in pairs:
            if key in out:
                raise ContractError(f"duplicate JSON key {key!r} in {path}")
            out[key] = value
        return out

    return reject_duplicate


def read_json(path: Path) -> object:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle, object_pairs_hook=_reject_duplicate_hook(path))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError(f"cannot read JSON {path}: {exc}") from exc


def parse_json_bytes(data: bytes, path: Path) -> object:
    """read_json() over bytes already read: the same text decoding (UTF-8,
    universal newlines), duplicate-key rejection and error messages."""
    try:
        with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8") as handle:
            return json.load(handle, object_pairs_hook=_reject_duplicate_hook(path))
    except json.JSONDecodeError as exc:
        raise ContractError(f"cannot read JSON {path}: {exc}") from exc


def read_json_once(path: Path, reads: ReadOnce | None = None) -> object:
    return parse_json_bytes(read_bytes_once(path, reads), path)


def require_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
        raise ContractError(f"{field} must be a lowercase SHA-256")
    return value


def require_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ContractError(f"{field} must be a positive integer")
    return value


def validate_metadata(
    metadata: object,
    asset_dir: Path | None = None,
    reads: ReadOnce | None = None,
) -> dict:
    if not isinstance(metadata, dict):
        raise ContractError("metadata root must be an object")
    required = {
        "schema_version", "tag", "run_id", "run_attempt", "source_commit",
        "previous", "archive", "manifest", "titles", "changelog",
    }
    if set(metadata) != required:
        raise ContractError(f"metadata keys differ: missing={required - set(metadata)}, extra={set(metadata) - required}")
    if type(metadata["schema_version"]) is not int or metadata["schema_version"] != 1:
        raise ContractError("unsupported schema_version")
    tag = metadata["tag"]
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        raise ContractError("tag does not use the immutable run-scoped format")
    require_int(metadata["run_id"], "run_id")
    require_int(metadata["run_attempt"], "run_attempt")
    if not isinstance(metadata["source_commit"], str) or not re.fullmatch(r"[0-9a-f]{40}", metadata["source_commit"]):
        raise ContractError("source_commit must be a full lowercase Git SHA")

    previous = metadata["previous"]
    if previous is not None:
        if not isinstance(previous, dict) or set(previous) != {"tag", "metadata_sha256"}:
            raise ContractError("previous must be null or {tag,metadata_sha256}")
        if not isinstance(previous["tag"], str) or not previous["tag"]:
            raise ContractError("previous.tag must be non-empty")
        require_sha(previous["metadata_sha256"], "previous.metadata_sha256")

    archive = metadata["archive"]
    if not isinstance(archive, dict) or set(archive) != {"sha256", "size", "parts"}:
        raise ContractError("archive descriptor has unexpected keys")
    require_sha(archive["sha256"], "archive.sha256")
    if isinstance(archive["size"], bool) or not isinstance(archive["size"], int) or archive["size"] < 0:
        raise ContractError("archive.size must be a non-negative integer")
    parts = archive["parts"]
    if not isinstance(parts, list) or not parts:
        raise ContractError("archive.parts must be a non-empty array")
    names = []
    for index, descriptor in enumerate(parts):
        validate_descriptor(descriptor, f"archive.parts[{index}]")
        names.append(descriptor["name"])
    if names != sorted(names, key=os.fsencode) or len(set(names)) != len(names):
        raise ContractError("archive part names must be unique and bytewise-sorted")
    if sum(part["size"] for part in parts) != archive["size"]:
        raise ContractError("archive.size differs from the sum of part sizes")

    for field in ("manifest", "titles"):
        validate_descriptor(metadata[field], field)
    changelog = metadata["changelog"]
    if not isinstance(changelog, dict) or set(changelog) != {"name", "size", "sha256", "old_tag", "new_tag"}:
        raise ContractError("changelog descriptor has unexpected keys")
    validate_descriptor({key: changelog[key] for key in ("name", "size", "sha256")}, "changelog")
    expected_old = previous["tag"] if previous is not None else ""
    if changelog["old_tag"] != expected_old or changelog["new_tag"] != tag:
        raise ContractError("changelog old_tag/new_tag do not match the metadata chain")

    if asset_dir is not None:
        expected_names = [part["name"] for part in parts]
        expected_names.extend(metadata[field]["name"] for field in ("manifest", "titles", "changelog"))
        if len(expected_names) != len(set(expected_names)):
            raise ContractError("release asset names must be unique")
        reads = ReadOnce() if reads is None else reads
        computed_archive = validate_local_parts(asset_dir, parts, reads)
        for field in ("manifest", "titles", "changelog"):
            descriptor = metadata[field]
            local = asset_dir / descriptor["name"]
            if field == "changelog" and local.is_file() and not local.is_symlink():
                # The changelog is small and its JSON is checked below: read it
                # whole once so its descriptor and payload are the same bytes.
                read_bytes_once(local, reads)
            validate_local_descriptor(
                asset_dir,
                {key: descriptor[key] for key in ("name", "size", "sha256")},
                reads,
            )
        if computed_archive is None:
            computed_archive = combined_descriptor(asset_dir / part["name"] for part in parts)
        if computed_archive != archive:
            raise ContractError("local archive bytes do not match the combined descriptor")

        changelog_payload = read_json_once(asset_dir / changelog["name"], reads)
        if not isinstance(changelog_payload, dict):
            raise ContractError("changelog JSON must be an object")
        if changelog_payload.get("old_tag") != expected_old or changelog_payload.get("new_tag") != tag:
            raise ContractError("changelog JSON chain fields differ from metadata")
    return metadata


def validate_descriptor(descriptor: object, field: str) -> None:
    if not isinstance(descriptor, dict) or set(descriptor) != {"name", "size", "sha256"}:
        raise ContractError(f"{field} must be a file descriptor")
    name = descriptor["name"]
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ContractError(f"{field}.name must be a basename")
    size = descriptor["size"]
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise ContractError(f"{field}.size must be a non-negative integer")
    require_sha(descriptor["sha256"], f"{field}.sha256")


def validate_local_descriptor(directory: Path, descriptor: dict, reads: ReadOnce | None = None) -> None:
    path = directory / descriptor["name"]
    actual = file_descriptor(path, reads)
    if actual != descriptor:
        raise ContractError(f"asset differs from descriptor: {path}")


def validate_local_parts(directory: Path, parts: list[dict], reads: ReadOnce) -> dict | None:
    """Check every part against its descriptor, in order, reading each once.

    Returns the combined descriptor of those same bytes (what
    combined_descriptor() would compute), or None in the one case it cannot be
    derived from this pass: some, but not all, parts were already measured
    under these exact paths, and the caller then re-reads the whole stream.
    """
    paths = [directory / part["name"] for part in parts]
    keys = tuple(ReadOnce.key(path) for path in paths)
    if keys in reads.archives:
        for descriptor in parts:
            validate_local_descriptor(directory, descriptor, reads)
        return reads.archives[keys]
    if any(key in reads.files for key in keys):
        for descriptor in parts:
            validate_local_descriptor(directory, descriptor, reads)
        return None
    combined = _combined_hasher(len(parts))
    streamed = []
    total_size = 0
    for descriptor, path, key in zip(parts, paths, keys):
        if not path.is_file() or path.is_symlink():
            raise ContractError(f"required release file is not a regular file: {path}")
        size, part_sha256, stat_size = _stream_part(path, combined)
        reads.files[key] = {"name": path.name, "size": stat_size, "sha256": part_sha256}
        if reads.files[key] != descriptor:
            raise ContractError(f"asset differs from descriptor: {path}")
        streamed.append({"name": path.name, "size": size, "sha256": part_sha256})
        total_size += size
    computed = {"sha256": _combined_hexdigest(combined, streamed), "size": total_size, "parts": streamed}
    reads.archives[keys] = computed
    return computed


def build(args: argparse.Namespace) -> int:
    reads = ReadOnce()
    archive = combined_descriptor((Path(path) for path in args.archive_part), reads)
    manifest = Path(args.manifest)
    titles = Path(args.titles)
    changelog_path = Path(args.changelog)
    changelog_payload = read_json_once(changelog_path, reads)
    if not isinstance(changelog_payload, dict):
        raise ContractError("changelog JSON must be an object")

    previous = None
    if args.previous_tag or args.previous_metadata_sha256:
        if not args.previous_tag or not args.previous_metadata_sha256:
            raise ContractError("previous tag and metadata SHA must be supplied together")
        previous = {"tag": args.previous_tag, "metadata_sha256": require_sha(args.previous_metadata_sha256, "previous metadata SHA")}
    expected_old = previous["tag"] if previous else ""
    if changelog_payload.get("old_tag") != expected_old or changelog_payload.get("new_tag") != args.tag:
        raise ContractError("changelog old_tag/new_tag do not match build inputs")

    metadata = {
        "schema_version": 1,
        "tag": args.tag,
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "source_commit": args.source_commit,
        "previous": previous,
        "archive": archive,
        "manifest": file_descriptor(manifest, reads),
        "titles": file_descriptor(titles, reads),
        "changelog": {
            **file_descriptor(changelog_path, reads),
            "old_tag": expected_old,
            "new_tag": args.tag,
        },
    }
    validate_metadata(metadata, asset_dir=manifest.parent, reads=reads)
    Path(args.output).write_bytes(canonical_bytes(metadata))
    print(hashlib.sha256(canonical_bytes(metadata)).hexdigest())
    return 0


def validate(args: argparse.Namespace) -> int:
    path = Path(args.metadata)
    # One read: the parsed metadata, the canonical-bytes check and the printed
    # digest all describe the same snapshot of the file.
    data = read_bytes_once(path)
    metadata = parse_json_bytes(data, path)
    validate_metadata(metadata, Path(args.asset_dir) if args.asset_dir else None)
    if data != canonical_bytes(metadata):
        raise ContractError("release_metadata.json is not canonical")
    print(hashlib.sha256(data).hexdigest())
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    sub = root.add_subparsers(dest="command", required=True)
    create = sub.add_parser("build")
    create.add_argument("--tag", required=True)
    create.add_argument("--run-id", required=True, type=int)
    create.add_argument("--run-attempt", required=True, type=int)
    create.add_argument("--source-commit", required=True)
    create.add_argument("--previous-tag", default="")
    create.add_argument("--previous-metadata-sha256", default="")
    create.add_argument("--archive-part", action="append", required=True)
    create.add_argument("--manifest", required=True)
    create.add_argument("--titles", required=True)
    create.add_argument("--changelog", required=True)
    create.add_argument("--output", required=True)
    create.set_defaults(func=build)
    check = sub.add_parser("validate")
    check.add_argument("--metadata", required=True)
    check.add_argument("--asset-dir", default="")
    check.set_defaults(func=validate)
    return root


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        return args.func(args)
    except ContractError as exc:
        print(f"release contract error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

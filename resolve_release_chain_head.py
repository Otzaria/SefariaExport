#!/usr/bin/env python3
"""Resolve the unique head of every published immutable Sefaria release."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from release_contract import ContractError, canonical_bytes, read_json, sha256_file, validate_metadata


class ChainHeadError(ValueError):
    pass


@dataclass(frozen=True)
class PublishedMetadata:
    tag: str
    digest: str
    previous: tuple[str, str] | None

    @property
    def identity(self) -> tuple[str, str]:
        return self.tag, self.digest


def find_chain_head(nodes: list[PublishedMetadata]) -> PublishedMetadata | None:
    if not nodes:
        return None
    by_identity = {}
    by_tag = {}
    for node in nodes:
        if node.identity in by_identity or node.tag in by_tag:
            raise ChainHeadError(f"duplicate immutable metadata identity for tag {node.tag}")
        by_identity[node.identity] = node
        by_tag[node.tag] = node

    referenced = set()
    baselines = []
    child_counts = {}
    for node in nodes:
        if node.previous is None:
            baselines.append(node.identity)
            continue
        if node.previous not in by_identity:
            raise ChainHeadError(f"{node.tag} points to missing metadata identity {node.previous}")
        referenced.add(node.previous)
        child_counts[node.previous] = child_counts.get(node.previous, 0) + 1
        if child_counts[node.previous] > 1:
            raise ChainHeadError(f"immutable release fork after {node.previous}")
    if len(baselines) != 1:
        raise ChainHeadError(f"expected one immutable baseline, found {len(baselines)}")
    heads = [node for node in nodes if node.identity not in referenced]
    if len(heads) != 1:
        raise ChainHeadError(f"expected one immutable chain head, found {len(heads)}")

    visited = set()
    current = heads[0]
    while True:
        if current.identity in visited:
            raise ChainHeadError(f"cycle in immutable release chain at {current.tag}")
        visited.add(current.identity)
        if current.previous is None:
            break
        current = by_identity[current.previous]
    if len(visited) != len(nodes):
        raise ChainHeadError("published immutable metadata contains disconnected chains")
    return heads[0]


METADATA_NAME = "release_metadata.json"

# Bounded fan-out for the per-release metadata downloads.  The chain grows by
# one release a week (44 of 65 published releases carried release_metadata.json
# on 2026-12-03) and the serial loop made the runner step take 36 s (run
# 47136540548).  Measured from a workstation against the real repository: one
# `gh release download <tag>` ~1.9 s vs one `gh api .../releases/assets/<id>`
# ~0.7 s; whole resolver: old 87 s, by-id serial 35 s, 8 workers 6.9 s,
# 16 workers 4.8 s.  Eight keeps well inside GitHub's concurrency guidance.
DEFAULT_DOWNLOAD_WORKERS = 8
MAX_DOWNLOAD_WORKERS = 32
WORKERS_ENV = "SEFARIA_CHAIN_HEAD_WORKERS"


def published_releases(repo: str) -> list[dict]:
    """Every published (non-draft) release with its asset descriptors.

    Each returned release is ``{"tag", "assets", "metadata_asset_ids"}``:
    ``assets`` keeps the exact ``{name,size,digest}`` shape the contract checks
    use, and ``metadata_asset_ids`` lists the API ids of the assets named
    release_metadata.json, so their bytes are fetched by id from this same
    listing instead of by a second tag lookup.
    """
    command = [
        "gh", "api", "--paginate", f"repos/{repo}/releases?per_page=100",
        "--jq",
        '.[] | select(.draft|not) | {tag:.tag_name,assets:[.assets[]|{id:.id,name:.name,size:.size,digest:.digest}]} | @json',
    ]
    output = subprocess.check_output(command, text=True)
    releases = []
    for line in output.splitlines():
        try:
            release = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ChainHeadError(f"invalid GitHub release API row: {line!r}") from exc
        if not isinstance(release, dict) or set(release) != {"tag", "assets"}:
            raise ChainHeadError("GitHub release API row has an unexpected shape")
        if not isinstance(release["tag"], str) or not isinstance(release["assets"], list):
            raise ChainHeadError("GitHub release API identity/assets are invalid")
        assets = []
        metadata_asset_ids = []
        for asset in release["assets"]:
            if not isinstance(asset, dict) or set(asset) != {"id", "name", "size", "digest"}:
                raise ChainHeadError("GitHub release API asset has an unexpected shape")
            if isinstance(asset["id"], bool) or not isinstance(asset["id"], int) or asset["id"] <= 0:
                raise ChainHeadError("GitHub release API asset id is invalid")
            if not isinstance(asset["name"], str):
                raise ChainHeadError("GitHub release API asset name is invalid")
            if isinstance(asset["size"], bool) or not isinstance(asset["size"], int) or asset["size"] < 0:
                raise ChainHeadError("GitHub release API asset size is invalid")
            if asset["digest"] is not None and not isinstance(asset["digest"], str):
                raise ChainHeadError("GitHub release API asset digest is invalid")
            assets.append({key: asset[key] for key in ("name", "size", "digest")})
            if asset["name"] == METADATA_NAME:
                metadata_asset_ids.append(asset["id"])
        releases.append({
            "tag": release["tag"],
            "assets": assets,
            "metadata_asset_ids": metadata_asset_ids,
        })
    return releases


DOWNLOAD_BACKOFF_SECONDS = (2, 6)


def download_metadata_asset(repo: str, asset_id: int, sleep=time.sleep) -> bytes:
    """The raw bytes of one release asset, fetched by its API id.

    `gh` keeps authentication and the cross-host redirect to the asset store
    (where the token must not be forwarded) out of this code.  The bytes are
    not trusted here: the caller checks them against the listing's size and
    sha256 digest and the full metadata contract — which is also why a failed
    call may simply be repeated: a retry can only ever return bytes that pass
    the same checks.  Up to 8 of these run at once, so one transient 5xx or
    secondary rate limit no longer ends the weekly on its first step.
    """
    for attempt in range(len(DOWNLOAD_BACKOFF_SECONDS) + 1):
        try:
            completed = subprocess.run(
                [
                    "gh", "api",
                    "-H", "Accept: application/octet-stream",
                    f"repos/{repo}/releases/assets/{asset_id}",
                ],
                check=True,
                stdout=subprocess.PIPE,
            )
            return completed.stdout
        except subprocess.CalledProcessError:
            if attempt == len(DOWNLOAD_BACKOFF_SECONDS):
                raise
            sleep(DOWNLOAD_BACKOFF_SECONDS[attempt])
    raise AssertionError("unreachable")


def download_workers() -> int:
    raw = os.environ.get(WORKERS_ENV, "")
    if not raw:
        return DEFAULT_DOWNLOAD_WORKERS
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_DOWNLOAD_WORKERS:
        raise ChainHeadError(f"{WORKERS_ENV} must be an integer from 1 to {MAX_DOWNLOAD_WORKERS}")
    return int(raw)


def verify_api_descriptor(descriptor: dict, api_assets: list[dict], field: str) -> None:
    matches = [asset for asset in api_assets if asset.get("name") == descriptor["name"]]
    if len(matches) != 1:
        raise ChainHeadError(
            f"{field} must exist exactly once in the published release; found {len(matches)}"
        )
    asset = matches[0]
    if set(asset) != {"name", "size", "digest"}:
        raise ChainHeadError(f"GitHub API descriptor for {field} has unexpected fields")
    if asset["size"] != descriptor["size"] or asset["digest"] != f"sha256:{descriptor['sha256']}":
        raise ChainHeadError(f"GitHub API size/digest differs from metadata for {field}")


def verify_release_asset_contract(metadata: dict, metadata_path: Path, api_assets: list[dict]) -> None:
    metadata_descriptor = {
        "name": "release_metadata.json",
        "size": metadata_path.stat().st_size,
        "sha256": sha256_file(metadata_path),
    }
    descriptors = [("release_metadata", metadata_descriptor)]
    descriptors.extend(
        (f"archive.parts[{index}]", descriptor)
        for index, descriptor in enumerate(metadata["archive"]["parts"])
    )
    descriptors.extend(
        (field, {key: metadata[field][key] for key in ("name", "size", "sha256")})
        for field in ("manifest", "titles", "changelog")
    )
    names = [descriptor["name"] for _, descriptor in descriptors]
    if len(names) != len(set(names)):
        raise ChainHeadError("metadata-declared release asset names are not unique")
    for field, descriptor in descriptors:
        verify_api_descriptor(descriptor, api_assets, field)


def resolution_result(head: PublishedMetadata | None) -> dict:
    if head is None:
        return {
            "schema_version": 1,
            "has_immutable_chain": False,
            "is_initial": True,
            "tag": "",
            "metadata_sha256": "",
        }
    return {
        "schema_version": 1,
        "has_immutable_chain": True,
        "is_initial": False,
        "tag": head.tag,
        "metadata_sha256": head.digest,
    }


def validate_initial_permission(result: dict, allow_initial_baseline: bool) -> None:
    is_initial = result.get("is_initial")
    has_chain = result.get("has_immutable_chain")
    if (
        not isinstance(is_initial, bool)
        or not isinstance(has_chain, bool)
        or has_chain == is_initial
    ):
        raise ChainHeadError("resolution has inconsistent initial/chain state")
    if is_initial and not allow_initial_baseline:
        raise ChainHeadError(
            "no published immutable metadata exists; allow_initial_baseline=true is required once"
        )
    if not is_initial and allow_initial_baseline:
        raise ChainHeadError(
            "allow_initial_baseline=true is forbidden after the immutable chain exists"
        )


def resolve_chain(
    repo: str,
    *,
    lister=published_releases,
    downloader=download_metadata_asset,
    workers: int | None = None,
) -> tuple[dict, bytes | None]:
    """Resolve the chain head and return it with its exact verified bytes.

    Downloads run concurrently, but every node is validated in listing order
    by the same code as before, so the result, and the first error reported
    for a bad chain, do not depend on which download finishes first.
    """
    workers = download_workers() if workers is None else workers
    started = time.monotonic()
    releases = lister(repo)
    listed = time.monotonic()
    nodes = []
    verified_bytes: dict[tuple[str, str], bytes] = {}
    executor = ThreadPoolExecutor(max_workers=workers)
    try:
        # Only releases with exactly one metadata asset are fetched; a
        # release with two still fails below at its place in the order.
        pending = {
            index: executor.submit(downloader, repo, release["metadata_asset_ids"][0])
            for index, release in enumerate(releases)
            if len(release["metadata_asset_ids"]) == 1
        }
        with tempfile.TemporaryDirectory(prefix="sefaria-chain-head-") as temporary:
            root = Path(temporary)
            for index, release in enumerate(releases):
                tag = release["tag"]
                metadata_assets = [asset for asset in release["assets"] if asset.get("name") == METADATA_NAME]
                if not metadata_assets:
                    continue
                if len(metadata_assets) != 1:
                    raise ChainHeadError(f"release_metadata.json occurs more than once in release {tag}")
                destination = root / hashlib.sha256(tag.encode("utf-8")).hexdigest()
                destination.mkdir()
                path = destination / METADATA_NAME
                path.write_bytes(pending[index].result())
                metadata = validate_metadata(read_json(path))
                if metadata["tag"] != tag:
                    raise ChainHeadError(f"release tag and metadata tag differ: {tag}")
                on_disk = path.read_bytes()
                if on_disk != canonical_bytes(metadata):
                    raise ChainHeadError(f"release_metadata.json is not canonical: {tag}")
                verify_release_asset_contract(metadata, path, release["assets"])
                digest = sha256_file(path)
                previous = metadata["previous"]
                node = PublishedMetadata(
                    tag=tag,
                    digest=digest,
                    previous=(previous["tag"], previous["metadata_sha256"]) if previous else None,
                )
                nodes.append(node)
                verified_bytes[node.identity] = on_disk
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    head = find_chain_head(nodes)
    print(
        f"chain-head: releases={len(releases)} metadata={len(nodes)} workers={workers} "
        f"list_s={listed - started:.1f} fetch_validate_s={time.monotonic() - listed:.1f}",
        file=sys.stderr,
    )
    return resolution_result(head), (verified_bytes[head.identity] if head else None)


def resolve(repo: str) -> dict:
    return resolve_chain(repo)[0]


def write_head_metadata(directory: Path, data: bytes, expected_sha256: str) -> Path:
    """Write the head's already verified bytes for later workflow steps.

    The bytes are the ones checked against the GitHub digest and the contract
    above; the file is re-hashed after writing, and an existing file is never
    overwritten, so a stale copy can never stand in for the resolved head.
    """
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ChainHeadError("head metadata bytes differ from the resolved digest")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / METADATA_NAME
    if target.exists() or target.is_symlink():
        raise ChainHeadError(f"refusing to overwrite existing {target}")
    temporary = directory / f".{METADATA_NAME}.tmp-{os.getpid()}"
    temporary.write_bytes(data)
    os.replace(temporary, target)
    if sha256_file(target) != expected_sha256:
        raise ChainHeadError(f"written head metadata differs from the resolved digest: {target}")
    return target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--allow-initial-baseline", choices=("true", "false"), required=True)
    parser.add_argument(
        "--head-metadata-dir",
        default="",
        help="also write the head's verified release_metadata.json here (nothing on an initial baseline)",
    )
    try:
        args = parser.parse_args(argv)
        result, head_bytes = resolve_chain(args.repo)
        validate_initial_permission(result, args.allow_initial_baseline == "true")
        if args.head_metadata_dir and head_bytes is not None:
            write_head_metadata(Path(args.head_metadata_dir), head_bytes, result["metadata_sha256"])
        Path(args.output).write_bytes(canonical_bytes(result))
        return 0
    except (ChainHeadError, ContractError, subprocess.CalledProcessError) as exc:
        print(f"immutable chain-head error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

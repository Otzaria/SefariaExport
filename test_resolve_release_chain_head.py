import contextlib
import hashlib
import io
import json
import os
import random
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import issue8_baseline
import resolve_release_chain_head
from release_contract import canonical_bytes
from resolve_release_chain_head import (
    ChainHeadError,
    PublishedMetadata,
    find_chain_head,
    resolution_result,
    resolve_chain,
    validate_initial_permission,
    verify_release_asset_contract,
    write_head_metadata,
)


class ResolveReleaseChainHeadTest(unittest.TestCase):
    def node(self, tag, digest, previous=None):
        return PublishedMetadata(tag, digest * 64, previous)

    def test_legacy_releases_do_not_hide_the_unique_metadata_head(self):
        base = self.node("base", "a")
        head = self.node("head", "b", base.identity)
        self.assertEqual(head, find_chain_head([head, base]))

    def test_no_metadata_anywhere_is_the_only_empty_chain(self):
        self.assertIsNone(find_chain_head([]))
        self.assertEqual(
            {
                "schema_version": 1,
                "has_immutable_chain": False,
                "is_initial": True,
                "tag": "",
                "metadata_sha256": "",
            },
            resolution_result(None),
        )

    def test_initial_flag_is_allowed_exactly_once(self):
        initial = resolution_result(None)
        validate_initial_permission(initial, True)
        with self.assertRaises(ChainHeadError):
            validate_initial_permission(initial, False)

        head = self.node("head", "a")
        established = resolution_result(head)
        self.assertFalse(established["is_initial"])
        validate_initial_permission(established, False)
        with self.assertRaises(ChainHeadError):
            validate_initial_permission(established, True)

    def test_fork_is_rejected(self):
        base = self.node("base", "a")
        one = self.node("one", "b", base.identity)
        two = self.node("two", "c", base.identity)
        with self.assertRaises(ChainHeadError):
            find_chain_head([base, one, two])

    def test_missing_previous_metadata_is_rejected(self):
        child = self.node("child", "b", ("missing", "c" * 64))
        with self.assertRaises(ChainHeadError):
            find_chain_head([child])

    def release_fixture(self, root: Path):
        metadata_path = root / "release_metadata.json"
        metadata_path.write_bytes(b"{}")
        descriptor = lambda name, payload: {
            "name": name,
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        metadata = {
            "archive": {"parts": [descriptor("export.tar.zst", b"archive")]},
            "manifest": descriptor("manifest.txt", b"manifest"),
            "titles": descriptor("titles.json", b"titles"),
            "changelog": {**descriptor("changelog_diff.json", b"change"), "old_tag": "", "new_tag": "tag"},
        }
        descriptors = [
            {"name": "release_metadata.json", "size": 2, "sha256": hashlib.sha256(b"{}").hexdigest()},
            metadata["archive"]["parts"][0],
            metadata["manifest"],
            metadata["titles"],
            {key: metadata["changelog"][key] for key in ("name", "size", "sha256")},
        ]
        api_assets = [
            {"name": item["name"], "size": item["size"], "digest": "sha256:" + item["sha256"]}
            for item in descriptors
        ]
        return metadata_path, metadata, api_assets

    def test_complete_release_assets_are_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            path, metadata, assets = self.release_fixture(Path(directory))
            verify_release_asset_contract(metadata, path, assets)

    def test_partial_release_missing_mandatory_titles_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path, metadata, assets = self.release_fixture(Path(directory))
            assets = [asset for asset in assets if asset["name"] != "titles.json"]
            with self.assertRaises(ChainHeadError):
                verify_release_asset_contract(metadata, path, assets)

    def test_api_digest_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path, metadata, assets = self.release_fixture(Path(directory))
            assets[1]["digest"] = "sha256:" + "0" * 64
            with self.assertRaises(ChainHeadError):
                verify_release_asset_contract(metadata, path, assets)

    def test_cycle_beside_a_chain_is_rejected_as_disconnected(self):
        # Every cycle member is referenced, so no head walk can enter a cycle
        # without a fork; a cycle beside a valid chain is a disconnected chain.
        base = self.node("base", "a")
        head = self.node("head", "b", base.identity)
        one = self.node("one", "c", ("two", "d" * 64))
        two = self.node("two", "d", ("one", "c" * 64))
        with self.assertRaisesRegex(ChainHeadError, "disconnected"):
            find_chain_head([base, head, one, two])

    def test_multiple_baselines_are_rejected(self):
        with self.assertRaisesRegex(ChainHeadError, "expected one immutable baseline, found 2"):
            find_chain_head([self.node("a", "a"), self.node("b", "b")])

    def test_duplicate_tag_is_rejected(self):
        with self.assertRaisesRegex(ChainHeadError, "duplicate immutable metadata identity"):
            find_chain_head([self.node("a", "a"), self.node("a", "b")])


# ---------------------------------------------------------------------------
# Parallel resolver: real canonical metadata chains served by fakes.
# ---------------------------------------------------------------------------

def descriptor(name, payload):
    return {"name": name, "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


def make_release(tag, previous, run_id, *, canonical=True, metadata_tag=None):
    """(release_metadata bytes, API asset rows with ids) for one release."""
    parts = [descriptor(f"sefaria-exports-{tag}.tar.zst.part-0{i}", f"{tag}-{i}".encode()) for i in range(2)]
    combined = hashlib.sha256(b"".join(f"{tag}-{i}".encode() for i in range(2))).hexdigest()
    changelog = descriptor("changelog_diff.json", tag.encode())
    metadata = {
        "schema_version": 1,
        "tag": metadata_tag or tag,
        "run_id": run_id,
        "run_attempt": 1,
        "source_commit": "a" * 40,
        "previous": {"tag": previous[0], "metadata_sha256": previous[1]} if previous else None,
        "archive": {"sha256": combined, "size": sum(p["size"] for p in parts), "parts": parts},
        "manifest": descriptor("manifest.txt", b"m" + tag.encode()),
        "titles": descriptor("titles.json", b"t" + tag.encode()),
        "changelog": {**changelog, "old_tag": previous[0] if previous else "", "new_tag": metadata_tag or tag},
    }
    data = canonical_bytes(metadata) if canonical else json.dumps(metadata, indent=1).encode()
    files = [descriptor("release_metadata.json", data), *parts, metadata["manifest"],
             metadata["titles"], {k: changelog[k] for k in ("name", "size", "sha256")},
             descriptor("CHANGELOG.md", b"display")]
    assets = [
        {"id": run_id * 100 + index, "name": f["name"], "size": f["size"], "digest": "sha256:" + f["sha256"]}
        for index, f in enumerate(files)
    ]
    return data, assets


def tag_for(index):
    return f"2026-0{1 + index // 28}-{1 + index % 28:02d}_17-15-{1000 + index}-1"


def linear_chain(length, start=0):
    """Releases newest first, as the API lists them, plus a blob store by asset id."""
    releases, blobs, previous = [], {}, None
    for index in range(start, start + length):
        tag = tag_for(index)
        data, assets = make_release(tag, previous, 1000 + index)
        blobs[assets[0]["id"]] = data
        releases.append({"tag": tag, "draft": False, "assets": assets})
        previous = (tag, hashlib.sha256(data).hexdigest())
    return list(reversed(releases)), blobs


def api_view(releases):
    """What published_releases() returns for the fake API rows."""
    out = []
    for release in releases:
        if release.get("draft"):
            continue
        out.append({
            "tag": release["tag"],
            "assets": [{k: a[k] for k in ("name", "size", "digest")} for a in release["assets"]],
            "metadata_asset_ids": [a["id"] for a in release["assets"] if a["name"] == "release_metadata.json"],
        })
    return out


class ParallelResolverTest(unittest.TestCase):
    def resolve(self, releases, blobs, workers, jitter=0.0, seed=0):
        rng = random.Random(seed)
        delays = {asset_id: rng.random() * jitter for asset_id in blobs}
        calls = []
        lock = threading.Lock()

        def downloader(repo, asset_id):
            time.sleep(delays.get(asset_id, 0))
            with lock:
                calls.append(asset_id)
            if asset_id not in blobs:
                raise resolve_release_chain_head.subprocess.CalledProcessError(1, ["gh", "api", str(asset_id)])
            return blobs[asset_id]

        with contextlib.redirect_stderr(io.StringIO()):
            result = resolve_chain("o/r", lister=lambda repo: api_view(releases),
                                   downloader=downloader, workers=workers)
        return result, calls

    def outcome(self, releases, blobs, workers, jitter=0.0, seed=0):
        try:
            (result, data), _ = self.resolve(releases, blobs, workers, jitter, seed)
            return ("ok", canonical_bytes(result), data)
        except Exception as exc:  # the class and message are what is compared
            return ("error", type(exc).__name__, str(exc))

    def scenarios(self):
        releases, blobs = linear_chain(6)
        # Legacy releases without metadata and a draft never hide the head.
        legacy = [{"tag": "legacy-1", "draft": False, "assets": [{"id": 1, "name": "x", "size": 1, "digest": None}]},
                  {"tag": "draft", "draft": True, "assets": []}]
        yield "valid", releases + legacy, blobs

        fork_releases, fork_blobs = linear_chain(3)
        base = fork_releases[-1]
        base_identity = (base["tag"], hashlib.sha256(fork_blobs[base["assets"][0]["id"]]).hexdigest())
        data, assets = make_release(tag_for(50), base_identity, 1050)
        yield "fork", [{"tag": tag_for(50), "draft": False, "assets": assets}] + fork_releases, {**fork_blobs, assets[0]["id"]: data}

        orphan, orphan_blobs = linear_chain(3)
        data, assets = make_release(tag_for(51), (tag_for(99), "c" * 64), 1051)
        yield "missing-ancestor", [{"tag": tag_for(51), "draft": False, "assets": assets}] + orphan, {**orphan_blobs, assets[0]["id"]: data}

        two, two_blobs = linear_chain(2)
        other, other_blobs = linear_chain(2, start=10)
        yield "two-baselines", two + other, {**two_blobs, **other_blobs}

        dup, dup_blobs = linear_chain(3)
        dup[1] = {**dup[1], "assets": dup[1]["assets"] + [{**dup[1]["assets"][0], "id": 99999}]}
        yield "duplicate-metadata-asset", dup, dup_blobs

        bad_digest, bad_blobs = linear_chain(3)
        bad_digest[1]["assets"][2]["digest"] = "sha256:" + "0" * 64
        yield "api-digest-mismatch", bad_digest, bad_blobs

        wrong_tag, wrong_blobs = linear_chain(2)
        data, assets = make_release(tag_for(60), None, 1060, metadata_tag=tag_for(61))
        yield "tag-mismatch", wrong_tag + [{"tag": tag_for(60), "draft": False, "assets": assets}], {**wrong_blobs, assets[0]["id"]: data}

        pretty, pretty_blobs = linear_chain(2)
        data, assets = make_release(tag_for(70), None, 1070, canonical=False)
        yield "non-canonical", [{"tag": tag_for(70), "draft": False, "assets": assets}] + pretty, {**pretty_blobs, assets[0]["id"]: data}

        corrupt, corrupt_blobs = linear_chain(3)
        corrupt_blobs = dict(corrupt_blobs)
        first_id = corrupt[0]["assets"][0]["id"]
        corrupt_blobs[first_id] = corrupt_blobs[first_id].replace(b'"run_attempt":1', b'"run_attempt":2')
        yield "downloaded-bytes-differ-from-digest", corrupt, corrupt_blobs

        missing, missing_blobs = linear_chain(3)
        missing_blobs = {k: v for k, v in missing_blobs.items() if k != missing[1]["assets"][0]["id"]}
        yield "download-failure", missing, missing_blobs

        yield "empty", [], {}

    def test_result_is_independent_of_worker_count_and_completion_order(self):
        for name, releases, blobs in self.scenarios():
            with self.subTest(name):
                serial = self.outcome(releases, blobs, workers=1)
                for seed in range(3):
                    self.assertEqual(serial, self.outcome(releases, blobs, workers=8, jitter=0.02, seed=seed))
                if name not in ("valid", "empty"):
                    self.assertEqual("error", serial[0])

    def test_valid_chain_returns_the_head_and_its_exact_bytes(self):
        releases, blobs = linear_chain(6)
        (result, data), calls = self.resolve(releases, blobs, workers=8, jitter=0.01)
        self.assertEqual(releases[0]["tag"], result["tag"])
        self.assertEqual(blobs[releases[0]["assets"][0]["id"]], data)
        self.assertEqual(hashlib.sha256(data).hexdigest(), result["metadata_sha256"])
        self.assertEqual(sorted(blobs), sorted(calls))  # each metadata asset fetched exactly once

    def test_worker_knob_is_bounded(self):
        for raw in ("0", "33", "x", "-1"):
            with mock.patch.dict(os.environ, {resolve_release_chain_head.WORKERS_ENV: raw}):
                with self.assertRaises(ChainHeadError):
                    resolve_release_chain_head.download_workers()
        with mock.patch.dict(os.environ, {resolve_release_chain_head.WORKERS_ENV: ""}):
            self.assertEqual(8, resolve_release_chain_head.download_workers())

    def test_head_metadata_is_written_once_and_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            target_dir = Path(directory) / "previous-release"
            data = b'{"x":1}'
            digest = hashlib.sha256(data).hexdigest()
            with self.assertRaises(ChainHeadError):
                write_head_metadata(target_dir, data, "0" * 64)
            self.assertFalse((target_dir / "release_metadata.json").exists())
            path = write_head_metadata(target_dir, data, digest)
            self.assertEqual(data, path.read_bytes())
            self.assertEqual(["release_metadata.json"], os.listdir(target_dir))
            with self.assertRaisesRegex(ChainHeadError, "refusing to overwrite"):
                write_head_metadata(target_dir, data, digest)


FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
fixture = json.load(open(os.environ["FAKE_GH_FIXTURE"]))
args = sys.argv[1:]
if args[:2] == ["api", "--paginate"]:
    with_id = "{id:.id" in args[args.index("--jq") + 1]
    for release in fixture["releases"]:
        if release["draft"]:
            continue
        assets = [{k: a[k] for k in (("id",) if with_id else ()) + ("name", "size", "digest")} for a in release["assets"]]
        print(json.dumps({"tag": release["tag"], "assets": assets}))
    sys.exit(0)
if args[:2] == ["release", "download"]:
    tag, directory = args[2], args[args.index("--dir") + 1]
    for release in fixture["releases"]:
        if release["tag"] == tag:
            for asset in release["assets"]:
                if asset["name"] == "release_metadata.json" and str(asset["id"]) in fixture["blobs"]:
                    with open(os.path.join(directory, "release_metadata.json"), "wb") as fh:
                        fh.write(bytes.fromhex(fixture["blobs"][str(asset["id"])]))
                    sys.exit(0)
    sys.exit(1)
if args[:1] == ["api"] and "-H" in args:
    asset_id = args[-1].rsplit("/", 1)[1]
    if asset_id not in fixture["blobs"]:
        sys.exit(1)
    sys.stdout.buffer.write(bytes.fromhex(fixture["blobs"][asset_id]))
    sys.exit(0)
sys.exit(3)
'''


class BaselineDifferentialTest(unittest.TestCase):
    """The old serial resolver and the new one, end to end through a fake gh."""

    def run_main(self, main, root, name, releases, blobs, extra=()):
        fixture = root / f"{name}.json"
        fixture.write_text(json.dumps({"releases": releases, "blobs": {str(k): v.hex() for k, v in blobs.items()}}))
        output = root / f"{name}-{main.__module__}.out"
        stderr = io.StringIO()
        env = {"PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_FIXTURE": str(fixture)}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(stderr):
            code = main(["--repo", "o/r", "--output", str(output), "--allow-initial-baseline",
                         "true" if not blobs else "false", *extra])
        errors = [line for line in stderr.getvalue().splitlines() if line.startswith("immutable chain-head error:")]
        return code, errors, output.read_bytes() if output.exists() else None

    def test_outputs_and_errors_match_the_serial_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = issue8_baseline.load_baseline_module(
                "resolve_release_chain_head.py", "baseline_resolve_release_chain_head", root)
            if old is None:
                self.skipTest("baseline commit is not available in this checkout")
            (root / "bin").mkdir()
            fake = root / "bin" / "gh"
            fake.write_text(FAKE_GH)
            fake.chmod(0o755)
            for name, releases, blobs in ParallelResolverTest().scenarios():
                with self.subTest(name):
                    before = self.run_main(old.main, root, name, releases, blobs)
                    after = self.run_main(resolve_release_chain_head.main, root, name, releases, blobs)
                    if name == "download-failure":
                        # The failing command line differs (asset id instead of tag).
                        self.assertEqual((2, None), (before[0], before[2]))
                        self.assertEqual((2, None), (after[0], after[2]))
                    else:
                        self.assertEqual(before, after)
            # The head bytes written for the workflow are the published bytes.
            releases, blobs = linear_chain(4)
            head_dir = root / "previous-release"
            code, errors, output = self.run_main(
                resolve_release_chain_head.main, root, "head", releases, blobs,
                ("--head-metadata-dir", str(head_dir)))
            self.assertEqual((0, []), (code, errors))
            self.assertEqual(blobs[releases[0]["assets"][0]["id"]], (head_dir / "release_metadata.json").read_bytes())
            self.assertEqual(json.loads(output)["metadata_sha256"],
                             hashlib.sha256((head_dir / "release_metadata.json").read_bytes()).hexdigest())



class DownloadRetryTest(unittest.TestCase):
    def test_transient_failures_are_retried_then_surface(self):
        import subprocess as sp
        from unittest import mock
        import resolve_release_chain_head as resolver

        outcomes = [sp.CalledProcessError(1, "gh"), sp.CalledProcessError(1, "gh"),
                    sp.CompletedProcess(["gh"], 0, stdout=b"bytes")]
        sleeps = []

        def fake_run(*args, **kwargs):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with mock.patch.object(resolver.subprocess, "run", side_effect=fake_run):
            self.assertEqual(resolver.download_metadata_asset("o/r", 5, sleep=sleeps.append), b"bytes")
        self.assertEqual(sleeps, [2, 6])
        with mock.patch.object(resolver.subprocess, "run",
                               side_effect=sp.CalledProcessError(1, "gh")) as run:
            with self.assertRaises(sp.CalledProcessError):
                resolver.download_metadata_asset("o/r", 5, sleep=lambda _s: None)
        self.assertEqual(run.call_count, 3)


if __name__ == "__main__":
    unittest.main()

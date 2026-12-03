import hashlib
import json
import os
import pathlib
import shutil
import tempfile
import unittest
import argparse
import contextlib
import io
from collections import Counter
from pathlib import Path
from unittest import mock

import issue8_baseline
import release_contract


class ReleaseContractTest(unittest.TestCase):
    def test_combined_descriptor_is_sorted_and_hashes_the_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "b.part-01").write_bytes(b"second")
            (root / "a.part-00").write_bytes(b"first")
            result = release_contract.combined_descriptor([root / "b.part-01", root / "a.part-00"])
            self.assertEqual(["a.part-00", "b.part-01"], [part["name"] for part in result["parts"]])
            self.assertEqual(hashlib.sha256(b"firstsecond").hexdigest(), result["sha256"])
            self.assertEqual(11, result["size"])

    def test_metadata_rejects_wrong_chain(self):
        metadata = self._metadata()
        metadata["changelog"]["old_tag"] = "wrong"
        with self.assertRaises(release_contract.ContractError):
            release_contract.validate_metadata(metadata)

    def test_metadata_rejects_boolean_schema_version(self):
        metadata = self._metadata()
        metadata["schema_version"] = True
        with self.assertRaises(release_contract.ContractError):
            release_contract.validate_metadata(metadata)

    def test_canonical_bytes_are_stable_and_utf8(self):
        left = {"z": 1, "א": "עברית"}
        right = {"א": "עברית", "z": 1}
        self.assertEqual(release_contract.canonical_bytes(left), release_contract.canonical_bytes(right))
        self.assertNotIn(b"\\u", release_contract.canonical_bytes(left))

    def test_duplicate_json_key_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.json"
            path.write_text('{"a":1,"a":2}', encoding="utf-8")
            with self.assertRaises(release_contract.ContractError):
                release_contract.read_json(path)

    def test_build_and_validate_complete_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "export.tar.zst"
            manifest = root / "manifest.txt"
            titles = root / "titles.json"
            changelog = root / "changelog_diff.json"
            archive.write_bytes(b"archive")
            manifest.write_text("0" * 64 + "  ./json/book/merged.json\n", encoding="utf-8")
            titles.write_text('{"Book":"ספר"}', encoding="utf-8")
            changelog.write_text('{"old_tag":"","new_tag":"2026-07-16_18-00-123-1"}', encoding="utf-8")
            output = root / "release_metadata.json"
            args = argparse.Namespace(
                archive_part=[str(archive)],
                manifest=str(manifest),
                titles=str(titles),
                changelog=str(changelog),
                tag="2026-07-16_18-00-123-1",
                run_id=123,
                run_attempt=1,
                source_commit="1" * 40,
                previous_tag="",
                previous_metadata_sha256="",
                output=str(output),
            )
            with contextlib.redirect_stdout(io.StringIO()):
                release_contract.build(args)
            metadata = release_contract.read_json(output)
            release_contract.validate_metadata(metadata, root)
            self.assertEqual(release_contract.canonical_bytes(metadata), output.read_bytes())

    @staticmethod
    def _metadata():
        digest = "0" * 64
        return {
            "schema_version": 1,
            "tag": "2026-07-16_18-00-123-1",
            "run_id": 123,
            "run_attempt": 1,
            "source_commit": "1" * 40,
            "previous": {"tag": "old", "metadata_sha256": digest},
            "archive": {
                "sha256": digest,
                "size": 0,
                "parts": [{"name": "export.tar.zst", "size": 0, "sha256": digest}],
            },
            "manifest": {"name": "manifest.txt", "size": 0, "sha256": digest},
            "titles": {"name": "titles.json", "size": 0, "sha256": digest},
            "changelog": {
                "name": "changelog_diff.json",
                "size": 0,
                "sha256": digest,
                "old_tag": "old",
                "new_tag": "2026-07-16_18-00-123-1",
            },
        }


TAG = "2026-07-16_18-00-123-1"
PREVIOUS_TAG = "2026-07-09_18-00-122-1"


def write_release_inputs(root: Path, parts=(b"first-part-bytes", b"second", b"third!"), previous=True):
    """A complete release directory; returns build argv (without --output)."""
    names = []
    for index, payload in enumerate(parts):
        name = f"sefaria-exports-{TAG}.tar.zst.part-{index:02d}"
        (root / name).write_bytes(payload)
        names.append(name)
    (root / "manifest.txt").write_text("0" * 64 + "  ./json/book/merged.json\n", encoding="utf-8")
    (root / "titles.json").write_text('{"Book":"ספר"}', encoding="utf-8")
    old_tag = PREVIOUS_TAG if previous else ""
    (root / "changelog_diff.json").write_text(
        json.dumps({"old_tag": old_tag, "new_tag": TAG, "books": {"added": [{"en": "Book", "he": "ספר"}]}},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    argv = ["build", "--tag", TAG, "--run-id", "123", "--run-attempt", "1", "--source-commit", "1" * 40]
    if previous:
        argv += ["--previous-tag", PREVIOUS_TAG, "--previous-metadata-sha256", "2" * 64]
    # Given in reverse order on purpose: build sorts them bytewise.
    for name in reversed(names):
        argv += ["--archive-part", str(root / name)]
    argv += ["--manifest", str(root / "manifest.txt"), "--titles", str(root / "titles.json"),
             "--changelog", str(root / "changelog_diff.json")]
    return argv


def run_main(main, argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


@contextlib.contextmanager
def counted_reads():
    """Count every read-mode Path.open per absolute path."""
    counts = Counter()
    original = pathlib.Path.open

    def open_and_count(self, mode="r", *args, **kwargs):
        if "r" in mode and "+" not in mode:
            counts[os.path.abspath(self)] += 1
        return original(self, mode, *args, **kwargs)

    with mock.patch.object(pathlib.Path, "open", open_and_count):
        yield counts


class SingleReadTest(unittest.TestCase):
    def test_build_reads_every_input_exactly_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            argv = write_release_inputs(root) + ["--output", str(root / "release_metadata.json")]
            with counted_reads() as counts:
                code, _, err = run_main(release_contract.main, argv)
            self.assertEqual((0, ""), (code, err))
            inputs = sorted(p for p in root.iterdir() if p.name != "release_metadata.json")
            self.assertEqual(6, len(inputs))
            self.assertEqual({os.path.abspath(p): 1 for p in inputs}, dict(counts))

    def test_validate_reads_every_asset_and_the_metadata_exactly_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = root / "release_metadata.json"
            run_main(release_contract.main, write_release_inputs(root) + ["--output", str(metadata)])
            with counted_reads() as counts:
                code, out, err = run_main(
                    release_contract.main,
                    ["validate", "--metadata", str(metadata), "--asset-dir", str(root)])
            self.assertEqual((0, ""), (code, err))
            self.assertEqual(hashlib.sha256(metadata.read_bytes()).hexdigest() + "\n", out)
            self.assertEqual({os.path.abspath(p): 1 for p in root.iterdir()}, dict(counts))

    def test_part_outside_the_asset_directory_is_still_read_from_the_asset_directory(self):
        # build validates <manifest dir>/<part name>; a part given from another
        # directory is a different path and must be read there, not assumed equal.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            elsewhere = root / "elsewhere"
            elsewhere.mkdir()
            argv = write_release_inputs(root, parts=(b"only",))
            part = root / f"sefaria-exports-{TAG}.tar.zst.part-00"
            moved = elsewhere / part.name
            shutil.copyfile(part, moved)
            argv[argv.index(str(part))] = str(moved)
            output = ["--output", str(root / "release_metadata.json")]
            self.assertEqual(0, run_main(release_contract.main, argv + output)[0])
            part.write_bytes(b"ONLY")  # same size, different bytes in the asset dir
            code, _, err = run_main(release_contract.main, argv + output)
            self.assertEqual(2, code)
            self.assertIn("asset differs from descriptor", err)


class BaselineDifferentialTest(unittest.TestCase):
    """New build/validate against the pre-issue-#8 implementation."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.old = issue8_baseline.load_baseline_module(
            "release_contract.py", "baseline_release_contract", Path(self.temporary.name))
        if self.old is None:
            self.skipTest("baseline commit is not available in this checkout")

    def both(self, argv):
        return run_main(self.old.main, argv), run_main(release_contract.main, argv)

    def fresh(self, name, **kwargs):
        root = Path(self.temporary.name) / name
        root.mkdir()
        return root, write_release_inputs(root, **kwargs)

    def test_build_output_is_byte_identical(self):
        cases = {
            "three-parts": {}, "one-part": {"parts": (b"x" * 3_000_000,)},
            "initial": {"previous": False}, "empty-part": {"parts": (b"", b"tail")},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                root, argv = self.fresh(name, **kwargs)
                old_out, new_out = root / "old.json", root / "new.json"
                old_result = run_main(self.old.main, argv + ["--output", str(old_out)])
                new_result = run_main(release_contract.main, argv + ["--output", str(new_out)])
                self.assertEqual(old_result, new_result)
                self.assertEqual(0, new_result[0])
                self.assertEqual(old_out.read_bytes(), new_out.read_bytes())

    def test_build_rejections_are_identical(self):
        def symlink_part(root, argv):
            part = Path(argv[argv.index("--archive-part") + 1])
            real = root / "real.bin"
            part.rename(real)
            part.symlink_to(real)

        def missing_part(root, argv):
            Path(argv[argv.index("--archive-part") + 1]).unlink()

        def duplicate_name(root, argv):
            other = root / "dup"
            other.mkdir()
            part = Path(argv[argv.index("--archive-part") + 1])
            shutil.copyfile(part, other / part.name)
            argv += ["--archive-part", str(other / part.name)]

        def changelog_not_object(root, argv):
            (root / "changelog_diff.json").write_text("[]", encoding="utf-8")

        def changelog_wrong_chain(root, argv):
            (root / "changelog_diff.json").write_text('{"old_tag":"x","new_tag":"%s"}' % TAG, encoding="utf-8")

        def changelog_duplicate_key(root, argv):
            (root / "changelog_diff.json").write_text('{"old_tag":"a","old_tag":"b"}', encoding="utf-8")

        def changelog_symlink(root, argv):
            real = root / "real-changelog.json"
            (root / "changelog_diff.json").rename(real)
            (root / "changelog_diff.json").symlink_to(real)

        def changelog_missing(root, argv):
            (root / "changelog_diff.json").unlink()

        def titles_symlink(root, argv):
            real = root / "real-titles.json"
            (root / "titles.json").rename(real)
            (root / "titles.json").symlink_to(real)

        def bad_previous_sha(root, argv):
            argv[argv.index("--previous-metadata-sha256") + 1] = "XYZ"

        for mutate in (symlink_part, missing_part, duplicate_name, changelog_not_object, changelog_wrong_chain,
                       changelog_duplicate_key, changelog_symlink, changelog_missing, titles_symlink,
                       bad_previous_sha):
            with self.subTest(mutate.__name__):
                root, argv = self.fresh(mutate.__name__)
                mutate(root, argv)
                old_result, new_result = self.both(argv + ["--output", str(root / "out.json")])
                self.assertEqual(old_result, new_result)
                self.assertEqual(2, new_result[0])
                self.assertIn("release contract error:", new_result[2])

    def test_validate_rejections_are_identical(self):
        def part(root, index):
            return root / f"sefaria-exports-{TAG}.tar.zst.part-{index:02d}"

        def flip_byte(root):
            data = bytearray(part(root, 1).read_bytes())
            data[0] ^= 1
            part(root, 1).write_bytes(bytes(data))

        def truncate(root):
            part(root, 2).write_bytes(part(root, 2).read_bytes()[:-1])

        def swap_order(root):
            first, second = part(root, 0).read_bytes(), part(root, 1).read_bytes()
            part(root, 0).write_bytes(second)
            part(root, 1).write_bytes(first)

        def symlink(root):
            real = root / "real.bin"
            part(root, 1).rename(real)
            part(root, 1).symlink_to(real)

        def missing(root):
            part(root, 2).unlink()

        def manifest_changed(root):
            (root / "manifest.txt").write_text("1" * 64 + "  ./json/book/merged.json\n", encoding="utf-8")

        def changelog_missing(root):
            (root / "changelog_diff.json").unlink()

        def metadata(root):
            return json.loads((root / "release_metadata.json").read_bytes())

        def rewrite(root, value):
            (root / "release_metadata.json").write_bytes(release_contract.canonical_bytes(value))

        def changelog_json_chain_differs(root):
            # Consistent descriptor, inconsistent payload: only the JSON check catches it.
            path = root / "changelog_diff.json"
            path.write_text('{"old_tag":"other","new_tag":"%s"}' % TAG, encoding="utf-8")
            value = metadata(root)
            value["changelog"].update(size=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            rewrite(root, value)

        def combined_sha_wrong(root):
            value = metadata(root)
            value["archive"]["sha256"] = "3" * 64
            rewrite(root, value)

        def parts_reordered_in_metadata(root):
            value = metadata(root)
            value["archive"]["parts"].reverse()
            rewrite(root, value)

        def not_canonical(root):
            (root / "release_metadata.json").write_text(json.dumps(metadata(root), indent=1), encoding="utf-8")

        def metadata_missing(root):
            (root / "release_metadata.json").unlink()

        for mutate in (None, flip_byte, truncate, swap_order, symlink, missing, manifest_changed,
                       changelog_missing, changelog_json_chain_differs, combined_sha_wrong,
                       parts_reordered_in_metadata, not_canonical, metadata_missing):
            name = mutate.__name__ if mutate else "intact"
            with self.subTest(name):
                root, argv = self.fresh(f"validate-{name}")
                metadata_path = root / "release_metadata.json"
                self.assertEqual(0, run_main(release_contract.main, argv + ["--output", str(metadata_path)])[0])
                if mutate:
                    mutate(root)
                for asset_dir in ([], ["--asset-dir", str(root)]):
                    old_result, new_result = self.both(["validate", "--metadata", str(metadata_path), *asset_dir])
                    self.assertEqual(old_result, new_result)
                    if asset_dir and mutate:
                        self.assertEqual(2, new_result[0])
                        self.assertIn("release contract error:", new_result[2])


if __name__ == "__main__":
    unittest.main()

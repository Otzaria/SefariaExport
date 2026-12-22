"""17_build_combined_archive.sh: the deterministic tar stream and the zstd knobs.

Issue #8 (E13) asks for an archive that is a pure function of the exported
files: the same tree must give the same bytes whatever order the exporter
created it in and whatever mtimes it left.  GNU tar can do that (--sort=name,
--mtime, --owner/--group); modes are kept as they are, because they are what
consumers extract.  BSD tar cannot sort, so the script probes for it, insists
on it on Linux and only warns elsewhere.  These tests pin:

* two builds of one tree, created in opposite orders and at different mtimes,
  are byte-identical archives;
* extracting that archive yields exactly the names, bytes and modes a plain
  `tar -cf - -C exports .` stream yields, so consumers (which only extract) see
  no difference;
* the script's pipeline is exactly `<deterministic tar> | zstd <flags>` with
  the flags it prints;
* the fallback when no GNU tar is present: refuse on Linux, warn and still
  build a valid archive elsewhere;
* the env knobs: overrides are applied, and anything a consumer could not
  decode (a window above 2^27, an --ultra level) or that is not a number is
  rejected before tar starts.

Tests that need GNU tar (`tar` on Linux, Homebrew `gtar` on macOS) and zstd
skip with the reason when they are missing.
"""

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPT_17 = ROOT / "17_build_combined_archive.sh"
STAMP = "20261203T000000Z"
ARCHIVE = "sefaria-exports-%s.tar.zst" % STAMP

DETERMINISTIC = [
    "--sort=name", "--format=gnu", "--mtime=@946684800",
    "--owner=root:0", "--group=root:0",
]

# Names long enough to need GNU ././@LongLink headers, non-ASCII names (the
# real tree is Hebrew), and names whose byte order differs from a locale
# collation ("Zeta" sorts before "alpha" byte-wise), so the sort under test is
# really exercised.  No two names differ only by case: macOS's default APFS is
# case-insensitive.
FILES = {
    "authors.json": b'{"a": 1}\n',
    "json/Talmud/Bavli/Seder Moed/Shabbat/merged.json": b"x" * 70_000,
    "json/Talmud/Bavli/Seder Moed/Eruvin/merged.json": b"y" * 3_000,
    "json/Tanakh/Torah/Genesis/merged.json": b"z" * 12_345,
    "json/alpha/x.json": b"lower-case directory",
    "json/Zeta/x.json": b"upper-case directory",
    "links/links0.csv": b"Citing Ref,Cited Ref\r\n" * 500,
    "schemas/" + "שם" * 40 + ".json": b"\xd7\xa9" * 300,
    "schemas/" + "L" * 150 + ".json": b"long name",
    "textimages/fig_1.png": bytes(range(256)) * 40,
    "metadata/export_report.json": b"{}",
}


def _runs(command):
    try:
        return subprocess.run(command, capture_output=True, check=False).returncode == 0
    except OSError:
        return False


def _gnu_tar():
    """The binary the script itself would pick, or None."""
    with tempfile.TemporaryDirectory() as directory:
        for candidate in ("tar", "gtar"):
            if shutil.which(candidate) and _runs(
                [candidate] + DETERMINISTIC
                + ["--no-recursion", "-cf", os.devnull, "-C", directory, "."]
            ):
                return candidate
    return None


GNU_TAR = _gnu_tar()
HAVE_ZSTD = shutil.which("zstd") is not None
HAVE_BASH = shutil.which("bash") is not None
REAL_TAR = shutil.which("tar")


# 16a_fetch_textimages.py writes through a temp file and a rename, which
# leaves 0600 — the real asset has 1,895 such members.  Modes must survive.
PRIVATE = {"textimages/fig_1.png", "metadata/export_report.json"}


def _make_tree(root, reverse=False, mtime=1_600_000_000):
    exports = Path(root) / "exports"
    old = os.umask(0o022)
    try:
        exports.mkdir(parents=True)
        for name in sorted(FILES, reverse=reverse):
            path = exports / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(FILES[name])
            if name in PRIVATE:
                path.chmod(0o600)
    finally:
        os.umask(old)
    for path in sorted(exports.rglob("*"), reverse=True) + [exports]:
        os.utime(path, (mtime, mtime))
    return exports


def _env(workspace, shim_bin=None, **extra):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("SEFARIA_ZSTD_"):
            del env[key]
    env["TS_STAMP"] = STAMP
    env["GITHUB_WORKSPACE"] = str(workspace)
    env["LC_ALL"] = "C"
    if shim_bin is not None:
        env["PATH"] = str(shim_bin) + os.pathsep + env["PATH"]
    env.update(extra)
    return env


def _build(workspace, env):
    return subprocess.run(
        ["bash", str(SCRIPT_17)], cwd=str(workspace), env=env, text=True,
        capture_output=True, check=False,
    )


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _decompress(archive, out_tar):
    # No --long / --memory: exactly how every consumer decodes the asset.
    subprocess.run(["zstd", "-q", "-d", "-f", str(archive), "-o", str(out_tar)], check=True)


def _members(tar_path):
    """(name, type, mode, size, sha256) per member, in archive order."""
    rows = []
    with tarfile.open(tar_path, "r:") as archive:
        for member in archive.getmembers():
            digest = None
            if member.isfile():
                digest = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
            rows.append((member.name, member.type, member.mode, member.size, digest))
    return rows


def _write_shim(directory, name, body):
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


# A tar without --sort (BSD tar, busybox, an old GNU tar): it rejects the
# deterministic flags exactly like bsdtar does and otherwise behaves like the
# real one, so the fallback still produces a real archive.
NO_SORT_TAR = """#!/usr/bin/env bash
for arg in "$@"; do
  case "$arg" in --sort*) echo "tar: Option --sort is not supported" >&2; exit 1 ;; esac
done
exec "%s" "$@"
"""


class DeterministicArchiveTest(unittest.TestCase):

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and GNU_TAR,
                         "needs bash, zstd and a GNU tar (tar or gtar) that supports --sort=name")
    def test_same_tree_in_any_order_or_mtime_gives_identical_archive(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            _make_tree(one, reverse=False, mtime=1_600_000_000)
            _make_tree(two, reverse=True, mtime=1_700_000_123)
            first = _build(one, _env(one))
            second = _build(two, _env(two))
            self.assertEqual(0, first.returncode, first.stderr)
            self.assertEqual(0, second.returncode, second.stderr)
            self.assertIn("deterministic %s" % GNU_TAR, first.stdout)
            self.assertEqual(_sha(Path(one) / ARCHIVE), _sha(Path(two) / ARCHIVE))

            tar_path = Path(one) / "stream.tar"
            _decompress(Path(one) / ARCHIVE, tar_path)
            names = [row[0] for row in _members(tar_path)]
            # strcmp order within each directory: upper case before lower case.
            self.assertLess(names.index("./json/Talmud"), names.index("./json/Tanakh"))
            self.assertLess(names.index("./json/Zeta"), names.index("./json/alpha"))
            self.assertLess(names.index("./json/Tanakh/Torah/Genesis/merged.json"),
                            names.index("./json/Zeta"))
            with tarfile.open(tar_path, "r:") as archive:
                for member in archive.getmembers():
                    self.assertEqual(946684800, member.mtime, member.name)
                    self.assertEqual((0, 0), (member.uid, member.gid), member.name)
                    self.assertEqual(("root", "root"), (member.uname, member.gname), member.name)
                    expected = 0o755 if member.isdir() else (
                        0o600 if member.name[2:] in PRIVATE else 0o644)
                    self.assertEqual(expected, member.mode, member.name)

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and GNU_TAR and REAL_TAR,
                         "needs bash, zstd, tar and a GNU tar that supports --sort=name")
    def test_extraction_matches_the_plain_stream_consumers_used_to_get(self):
        """Same member names, types, modes, sizes and bytes as `tar -cf - -C
        exports .` — only the order and the recorded mtime/owner differ."""
        with tempfile.TemporaryDirectory() as workspace:
            exports = _make_tree(workspace)
            result = _build(workspace, _env(workspace))
            self.assertEqual(0, result.returncode, result.stderr)
            new_tar = Path(workspace) / "new.tar"
            _decompress(Path(workspace) / ARCHIVE, new_tar)
            old_tar = Path(workspace) / "old.tar"
            with open(old_tar, "wb") as out:
                subprocess.run([GNU_TAR, "-cf", "-", "-C", str(exports), "."],
                               stdout=out, check=True)
            self.assertEqual(sorted(_members(old_tar)), sorted(_members(new_tar)))
            regular = [row for row in _members(new_tar) if row[4] is not None]
            self.assertEqual(len(FILES), len(regular))

            # And an actual extraction reproduces every file byte for byte.
            target = Path(workspace) / "extract"
            target.mkdir()
            subprocess.run([REAL_TAR, "-xf", str(new_tar), "-C", str(target)], check=True)
            for name, data in FILES.items():
                self.assertEqual(data, (target / name).read_bytes(), name)

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and GNU_TAR,
                         "needs bash, zstd and a GNU tar that supports --sort=name")
    def test_the_script_is_exactly_deterministic_tar_piped_into_the_printed_zstd_flags(self):
        with tempfile.TemporaryDirectory() as workspace:
            exports = _make_tree(workspace)
            result = _build(workspace, _env(workspace))
            self.assertEqual(0, result.returncode, result.stderr)
            match = re.search(r"at zstd (.+?), (?:\d+|auto \(-T0\)) workers", result.stdout)
            self.assertIsNotNone(match, result.stdout)
            flags = match.group(1).split()
            tar = subprocess.run([GNU_TAR] + DETERMINISTIC + ["-cf", "-", "-C", str(exports), "."],
                                 capture_output=True, check=True).stdout
            expected = subprocess.run(["zstd", "-q", "-c", "-T1"] + flags, input=tar,
                                      capture_output=True, check=True).stdout
            self.assertEqual(hashlib.sha256(expected).hexdigest(), _sha(Path(workspace) / ARCHIVE))
            self.assertRegex(result.stdout, r"⏱️ tar \| zstd: wall \d+s, CPU user \d+s sys \d+s")


@unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and GNU_TAR,
                     "needs bash, zstd and a GNU tar that supports --sort=name")
class PackingBesideTheExportTest(unittest.TestCase):
    """With EXPORT_FINAL set the archive is started while the export still
    writes what sorts after json/."""

    LATE = ("links", "metadata", "schemas", "textimages", "json-", "json2", "line\nbreak")
    EXTRA = (" leading\tfile", "-C", "line\nbreak", "json-/late\nfile", "json2/book")

    def _extra_tree(self, exports):
        for name in self.EXTRA:
            path = exports / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"extra member")

    def _start(self, workspace):
        exports = _make_tree(workspace)
        self._extra_tree(exports)
        waiting = Path(workspace) / "waiting"
        waiting.mkdir()
        for name in self.LATE:
            (exports / name).rename(waiting / name)
        final = Path(workspace) / "export.final"
        process = subprocess.Popen(
            ["bash", str(SCRIPT_17)], cwd=str(workspace), text=True,
            env=_env(workspace, EXPORT_FINAL=str(final)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertTrue(any("json/ first" in line for line in iter(process.stdout.readline, "")))
        return exports, waiting, final, process

    def test_the_archive_is_the_one_a_finished_tree_gives(self):
        with tempfile.TemporaryDirectory() as whole, tempfile.TemporaryDirectory() as workspace:
            self._extra_tree(_make_tree(whole))
            self.assertEqual(0, _build(whole, _env(whole)).returncode)
            exports, waiting, final, process = self._start(workspace)
            time.sleep(1)
            for name in self.LATE:
                (waiting / name).rename(exports / name)
            final.touch()
            out, err = process.communicate(timeout=60)
            self.assertEqual(0, process.returncode, err)
            self.assertIn("✅ Archive created", out)
            self.assertEqual(_sha(Path(whole) / ARCHIVE), _sha(Path(workspace) / ARCHIVE))

    def test_a_text_that_changed_after_it_was_packed_stops_the_step(self):
        with tempfile.TemporaryDirectory() as workspace:
            exports, _waiting, final, process = self._start(workspace)
            time.sleep(1)
            (exports / "json/alpha/x.json").write_bytes(b"written again")
            final.touch()
            out, err = process.communicate(timeout=60)
            self.assertNotEqual(0, process.returncode)
            self.assertIn("changed while", err)
            self.assertNotIn("✅ Archive created", out)
            self.assertFalse((Path(workspace) / ARCHIVE).exists())
            self.assertFalse(list(Path(workspace).glob(".*.tar.zst.*")))

    def test_same_size_rewrite_with_restored_mtime_stops_the_step(self):
        with tempfile.TemporaryDirectory() as workspace:
            exports, _, final, process = self._start(workspace)
            time.sleep(0.1)
            path = exports / "json/alpha/x.json"
            before = path.stat()
            path.write_bytes(b"x" * before.st_size)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            final.touch()
            out, err = process.communicate(timeout=10)
            self.assertNotEqual(0, process.returncode)
            self.assertIn("changed while", err)
            self.assertFalse((Path(workspace) / ARCHIVE).exists())
            self.assertFalse(list(Path(workspace).glob(".*.tar.zst.*")))

    def test_either_failed_pipeline_process_stops_without_the_final_marker(self):
        for failing in ("tar", "zstd"):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as workspace:
                _make_tree(workspace)
                bindir = Path(workspace) / "shim-bin"
                if failing == "tar":
                    body = ("#!/bin/sh\n"
                            'for arg in "$@"; do [ "$arg" = -T ] && exit 7; done\n'
                            f'exec "{shutil.which(GNU_TAR)}" "$@"\n')
                    _write_shim(bindir, "tar", body)
                    _write_shim(bindir, "gtar", body)
                else:
                    _write_shim(bindir, "zstd", "#!/bin/sh\nexit 7\n")
                result = subprocess.run(["bash", str(SCRIPT_17)], cwd=workspace,
                                        env=_env(workspace, bindir, EXPORT_FINAL=str(Path(workspace) / "never")),
                                        capture_output=True, text=True, timeout=10)
                self.assertNotEqual(0, result.returncode)
                self.assertFalse((Path(workspace) / ARCHIVE).exists())
                self.assertFalse(list(Path(workspace).glob(".*.tar.zst.*")))


class StablePrefixSnapshotTest(unittest.TestCase):
    def test_late_tree_replacement_does_not_change_the_early_snapshot_or_statistics(self):
        with tempfile.TemporaryDirectory() as workspace:
            exports = _make_tree(workspace)
            def summary():
                return subprocess.run(["python3", str(ROOT / "archive_overlap.py"), "summary"],
                                      cwd=workspace, check=True, capture_output=True, text=True).stdout.split()
            before = summary()
            for name in ("links", "metadata", "schemas", "textimages"):
                shutil.rmtree(exports / name)
            for name in ("json-/late", "json2/late", "metadata/new-report.json"):
                path = exports / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"still being written")
            self.assertEqual(before, summary())
            stable = [data for name, data in FILES.items() if name.split("/")[0].encode() <= b"json"]
            self.assertEqual([len(stable), sum(map(len, stable))], list(map(int, before[1:])))


class FallbackTest(unittest.TestCase):

    def _shims(self, workspace, system):
        bindir = Path(workspace) / "shim-bin"
        body = NO_SORT_TAR % REAL_TAR
        _write_shim(bindir, "tar", body)
        _write_shim(bindir, "gtar", body)
        _write_shim(bindir, "uname", "#!/usr/bin/env bash\necho %s\n" % system)
        return bindir

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and REAL_TAR, "needs bash, zstd and tar")
    def test_linux_without_a_sorting_tar_refuses_to_build(self):
        with tempfile.TemporaryDirectory() as workspace:
            _make_tree(workspace)
            result = _build(workspace, _env(workspace, self._shims(workspace, "Linux")))
            self.assertNotEqual(0, result.returncode)
            self.assertIn("required on Linux for a reproducible archive", result.stderr)
            self.assertFalse((Path(workspace) / ARCHIVE).exists())

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and REAL_TAR, "needs bash, zstd and tar")
    def test_elsewhere_it_warns_and_still_builds_a_complete_archive(self):
        with tempfile.TemporaryDirectory() as workspace:
            _make_tree(workspace)
            result = _build(workspace, _env(workspace, self._shims(workspace, "Darwin")))
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("NON-deterministic", result.stderr)
            self.assertIn("plain tar", result.stdout)
            tar_path = Path(workspace) / "stream.tar"
            _decompress(Path(workspace) / ARCHIVE, tar_path)
            got = {row[0]: row[4] for row in _members(tar_path) if row[4] is not None}
            want = {"./" + name: hashlib.sha256(data).hexdigest() for name, data in FILES.items()}
            self.assertEqual(want, got)


class PipelineFailureTest(unittest.TestCase):
    """The tar | zstd pipeline now runs under bash's `time` keyword inside a
    redirected group; a failure on either side must still stop the step."""

    def _run_with(self, workspace, name, body):
        bindir = Path(workspace) / "shim-bin"
        _write_shim(bindir, name, body)
        return _build(workspace, _env(workspace, bindir))

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and REAL_TAR, "needs bash, zstd and tar")
    def test_a_failing_zstd_aborts_the_step(self):
        with tempfile.TemporaryDirectory() as workspace:
            _make_tree(workspace)
            result = self._run_with(workspace, "zstd",
                                    "#!/usr/bin/env bash\ncat >/dev/null\necho 'zstd: boom' >&2\nexit 1\n")
            self.assertNotEqual(0, result.returncode)
            self.assertIn("zstd: boom", result.stderr)
            self.assertNotIn("✅ Archive created", result.stdout)

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and GNU_TAR, "needs bash, zstd and a GNU tar")
    def test_a_failing_tar_aborts_the_step(self):
        # Passes the --no-recursion probe, fails the real archive run.
        body = ("#!/usr/bin/env bash\n"
                'for a in "$@"; do [ "$a" = --no-recursion ] && exec "%s" "$@"; done\n'
                "echo 'tar: boom' >&2\nexit 2\n") % shutil.which(GNU_TAR)
        with tempfile.TemporaryDirectory() as workspace:
            _make_tree(workspace)
            bindir = Path(workspace) / "shim-bin"
            _write_shim(bindir, "tar", body)
            _write_shim(bindir, "gtar", body)
            result = _build(workspace, _env(workspace, bindir))
            self.assertNotEqual(0, result.returncode)
            self.assertIn("tar: boom", result.stderr)
            self.assertNotIn("✅ Archive created", result.stdout)


class KnobTest(unittest.TestCase):

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and REAL_TAR, "needs bash, zstd and tar")
    def test_invalid_or_undecodable_settings_are_rejected_before_tar_runs(self):
        cases = {
            "SEFARIA_ZSTD_LEVEL": ("0", "20", "22", "x", "-3", "19 ", "0019"),
            "SEFARIA_ZSTD_LONG": ("28", "31", "9", "x", "27M"),
            "SEFARIA_ZSTD_JOB": ("0", "16G", "-1M", "M", "16 M", "1000M"),
            "SEFARIA_ZSTD_OVLOG": ("10", "x", "-1"),
        }
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as workspace:
                    _make_tree(workspace)
                    result = _build(workspace, _env(workspace, **{key: value}))
                    self.assertNotEqual(0, result.returncode, result.stdout)
                    self.assertIn(key, result.stderr)
                    self.assertNotIn("📦 Compressing", result.stdout)
                    self.assertFalse((Path(workspace) / ARCHIVE).exists())

    @unittest.skipUnless(HAVE_BASH and HAVE_ZSTD and REAL_TAR, "needs bash, zstd and tar")
    def test_overrides_reach_zstd_and_empty_means_default(self):
        with tempfile.TemporaryDirectory() as workspace:
            _make_tree(workspace)
            default = _build(workspace, _env(workspace, SEFARIA_ZSTD_LEVEL="", SEFARIA_ZSTD_LONG=""))
            self.assertEqual(0, default.returncode, default.stderr)
            default_flags = re.search(r"at zstd (.+?), ", default.stdout).group(1)
            self.assertTrue(default_flags.startswith("-16 "), default_flags)
            self.assertIn("--long=27", default_flags)
            self.assertIn("-B16M --zstd=ovlog=6", default_flags)

            (Path(workspace) / ARCHIVE).unlink()
            custom = _build(workspace, _env(workspace, SEFARIA_ZSTD_LEVEL="3", SEFARIA_ZSTD_LONG="0",
                                            SEFARIA_ZSTD_JOB="8M", SEFARIA_ZSTD_OVLOG="5"))
            self.assertEqual(0, custom.returncode, custom.stderr)
            self.assertIn("at zstd -3 -B8M --zstd=ovlog=5, ", custom.stdout)
            subprocess.run(["zstd", "-q", "-t", str(Path(workspace) / ARCHIVE)], check=True)


class ScriptContractTest(unittest.TestCase):

    def test_window_never_exceeds_what_consumers_decode_by_default(self):
        text = SCRIPT_17.read_text(encoding="utf-8")
        self.assertIn('ZSTD_LEVEL="${SEFARIA_ZSTD_LEVEL:-16}"', text)
        self.assertIn('ZSTD_LONG="${SEFARIA_ZSTD_LONG:-27}"', text)
        self.assertIn('uint_in_range "${ZSTD_LONG}" 10 27', text)
        self.assertIn('uint_in_range "${ZSTD_LEVEL}" 1 19', text)
        self.assertNotIn("--ultra", re.sub(r"#.*", "", text))

    def test_the_deterministic_flags_are_the_ones_tested_here(self):
        text = SCRIPT_17.read_text(encoding="utf-8")
        block = re.search(r"TAR_DETERMINISTIC_FLAGS=\(\n(.*?)\n\)", text, re.S)
        self.assertIsNotNone(block)
        self.assertEqual(DETERMINISTIC, block.group(1).split())


if __name__ == "__main__":
    unittest.main()

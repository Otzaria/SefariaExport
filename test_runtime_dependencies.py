"""Runtime dependency steps 05-08 and the host-side ref resolver (E08).

The guarantees under test:
  * pip is skipped only when the checked-out requirements.txt is byte-identical
    to the one baked into the image's venv;
  * any other case is a cold install into an empty venv, never an install on
    top of a different dependency set — and a venv this pipeline did not bake
    is never cleared;
  * the checkout is exactly the requested (or baked) commit;
  * apt is touched only for packages that are really missing.
Every external tool (python, pip, apt-get, dpkg-query, sudo, curl) is a stub
on PATH that logs its argv, so nothing here installs anything.
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class _Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="deps-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "calls.log"
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("VIRTUAL_ENV", "SEFARIA_PROJECT_REF", "GITHUB_OUTPUT")}
        self.env["PATH"] = f"{self.bin}{os.pathsep}{self.env['PATH']}"
        self.env["CALL_LOG"] = str(self.log)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def run_script(self, name, *args, cwd=None):
        return subprocess.run(["bash", str(ROOT / name), *args], cwd=cwd or self.tmp, env=self.env,
                              capture_output=True, text=True)


class PipStepTest(_Sandbox):
    def setUp(self):
        super().setUp()
        for tool in ("python", "pip"):
            _stub(self.bin, tool, f'echo "{tool} $*" >> "$CALL_LOG"\n')
        self.req_dir = self.tmp / "Sefaria-Project"
        self.req_dir.mkdir()
        (self.req_dir / "requirements.txt").write_bytes(b"django==6.0.4\ngoogle-re2==1.1\n")
        self.venv = self.tmp / "venv"
        self.venv.mkdir()
        base = self.tmp / "base-python"
        _stub(self.tmp, "base-python", 'echo "base-python $*" >> "$CALL_LOG"\n')
        (self.venv / "pyvenv.cfg").write_text(f"home = /usr/bin\nexecutable = {base}\n")

    def bake(self, content: bytes):
        (self.venv / ".sefaria-requirements.txt").write_bytes(content)
        self.env["VIRTUAL_ENV"] = str(self.venv)

    def test_identical_baked_requirements_skip_pip_entirely(self):
        self.bake(b"django==6.0.4\ngoogle-re2==1.1\n")
        result = self.run_script("07_pip_install_requirements.sh")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("byte-identical", result.stdout)
        self.assertEqual([], self.calls())

    def test_one_byte_of_difference_recreates_the_venv_then_installs_cold(self):
        self.bake(b"django==6.0.4\ngoogle-re2==1.1")  # missing final newline only
        result = self.run_script("07_pip_install_requirements.sh")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([
            f"base-python -m venv --clear {self.venv}",
            "python -m pip install --upgrade pip setuptools wheel",
            "pip install -r requirements.txt",
        ], self.calls())

    def test_an_unbaked_venv_is_never_cleared(self):
        # A developer's own venv: no marker, so it is installed into as before.
        self.env["VIRTUAL_ENV"] = str(self.venv)
        result = self.run_script("07_pip_install_requirements.sh")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["python -m pip install --upgrade pip setuptools wheel",
                          "pip install -r requirements.txt"], self.calls())

    def test_without_a_venv_it_installs_as_it_always_did(self):
        result = self.run_script("07_pip_install_requirements.sh")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["python -m pip install --upgrade pip setuptools wheel",
                          "pip install -r requirements.txt"], self.calls())

    def test_a_directory_argument_is_what_the_dockerfile_bakes_from(self):
        build = self.tmp / "opt" / "requirements"
        build.mkdir(parents=True)
        (build / "requirements.txt").write_text("django==6.0.4\n")
        result = self.run_script("07_pip_install_requirements.sh", str(build))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("pip install -r requirements.txt", self.calls()[-1])

    def test_missing_requirements_fail(self):
        result = self.run_script("07_pip_install_requirements.sh", str(self.tmp / "nowhere"))
        self.assertNotEqual(0, result.returncode)

    def test_fallback_drops_google_re2_in_the_given_directory(self):
        result = self.run_script("08_fallback_built_google_re2.sh", str(self.req_dir))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("django==6.0.4\n", (self.req_dir / "req-no-re2.txt").read_text())
        self.assertEqual(["pip install -r req-no-re2.txt", "pip install built-google-re2"], self.calls())


class AptStepTest(_Sandbox):
    PACKAGES = ["libre2-dev", "pybind11-dev", "build-essential", "cmake", "ninja-build"]

    def setUp(self):
        super().setUp()
        _stub(self.bin, "apt-get", 'echo "apt-get $*" >> "$CALL_LOG"\n')
        _stub(self.bin, "sudo", 'exec "$@"\n')
        _stub(self.bin, "dpkg-query", 'for last; do :; done\n'
                                      'case " $INSTALLED " in *" $last "*) printf installed;; '
                                      '*) printf not-installed;; esac\n')

    def test_nothing_missing_means_no_apt_at_all(self):
        self.env["INSTALLED"] = " ".join(self.PACKAGES)
        result = self.run_script("06_install_build_deps.sh")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("already installed", result.stdout)
        self.assertEqual([], self.calls())

    def test_only_the_missing_packages_are_installed(self):
        self.env["INSTALLED"] = "libre2-dev pybind11-dev build-essential"
        result = self.run_script("06_install_build_deps.sh")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["apt-get -o Acquire::Retries=3 update -y",
                          "apt-get -o Acquire::Retries=3 install -y cmake ninja-build"], self.calls())


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class _UpstreamRepo(_Sandbox):
    def setUp(self):
        super().setUp()
        work = self.tmp / "upstream-work"
        work.mkdir()
        _git("init", "-q", "-b", "master", cwd=work)
        _git("config", "user.email", "t@example.invalid", cwd=work)
        _git("config", "user.name", "t", cwd=work)
        (work / "requirements.txt").write_text("django==5\n")
        _git("add", ".", cwd=work)
        _git("commit", "-q", "-m", "one", cwd=work)
        self.first = _git("rev-parse", "HEAD", cwd=work)
        (work / "requirements.txt").write_text("django==6\n")
        _git("commit", "-q", "-am", "two", cwd=work)
        self.second = _git("rev-parse", "HEAD", cwd=work)
        self.bare = self.tmp / "upstream.git"
        _git("clone", "-q", "--bare", str(work), str(self.bare), cwd=self.tmp)
        _git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=self.bare)
        self.env["SEFARIA_PROJECT_URL"] = f"file://{self.bare}"
        # Never inherit a developer's global git identity or hooks.
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"


class CloneStepTest(_UpstreamRepo):
    def setUp(self):
        super().setUp()
        self.work = self.tmp / "app"
        self.work.mkdir()
        self.env["SEFARIA_BAKED_REF_FILE"] = str(self.tmp / "no-baked-ref")

    def head(self):
        return (self.work / "Sefaria-Project.sha").read_text().strip()

    def test_an_explicit_ref_is_checked_out_exactly(self):
        self.env["SEFARIA_PROJECT_REF"] = self.first
        result = self.run_script("05_clone_sefaria_project.sh", cwd=self.work)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.first, self.head())
        self.assertEqual("django==5\n", (self.work / "Sefaria-Project/requirements.txt").read_text())

    def test_the_baked_ref_is_used_when_no_ref_is_given(self):
        baked = self.tmp / "baked-ref"
        baked.write_text(self.first + "\n")
        self.env["SEFARIA_BAKED_REF_FILE"] = str(baked)
        result = self.run_script("05_clone_sefaria_project.sh", cwd=self.work)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.first, self.head())
        self.assertIn("baked into the image", result.stdout)

    def test_the_explicit_ref_wins_over_the_baked_one(self):
        baked = self.tmp / "baked-ref"
        baked.write_text(self.first + "\n")
        self.env["SEFARIA_BAKED_REF_FILE"] = str(baked)
        self.env["SEFARIA_PROJECT_REF"] = self.second
        result = self.run_script("05_clone_sefaria_project.sh", cwd=self.work)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.second, self.head())

    def test_no_ref_at_all_tracks_the_default_branch(self):
        result = self.run_script("05_clone_sefaria_project.sh", cwd=self.work)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.second, self.head())

    def test_an_unknown_commit_fails_the_step(self):
        self.env["SEFARIA_PROJECT_REF"] = "0" * 40
        result = self.run_script("05_clone_sefaria_project.sh", cwd=self.work)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((self.work / "Sefaria-Project.sha").exists())


class ResolveRefTest(_UpstreamRepo):
    def setUp(self):
        super().setUp()
        self.checkout = self.tmp / "exporter"
        self.checkout.mkdir()
        shutil.copy(ROOT / "resolve_sefaria_project_ref.sh", self.checkout)
        # raw.githubusercontent.com layout, served from disk through curl's file://.
        raw = self.tmp / "raw"
        for sha, content in ((self.first, "django==5\n"), (self.second, "django==6\n")):
            (raw / sha).mkdir(parents=True)
            (raw / sha / "requirements.txt").write_text(content)
        self.env["SEFARIA_PROJECT_RAW_BASE"] = f"file://{raw}"
        self.output = self.tmp / "github_output"
        self.env["GITHUB_OUTPUT"] = str(self.output)

    def resolve(self, *args):
        return subprocess.run(["bash", str(self.checkout / "resolve_sefaria_project_ref.sh"), *args],
                              cwd=self.tmp, env=self.env, capture_output=True, text=True)

    def test_head_is_resolved_and_its_requirements_staged(self):
        result = self.resolve()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.second + "\n",
                         (self.checkout / "build/sefaria-ref/SEFARIA_PROJECT_REF").read_text())
        self.assertEqual("django==6\n",
                         (self.checkout / "build/sefaria-requirements/requirements.txt").read_text())
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        self.assertEqual(self.second, outputs["ref"])
        self.assertRegex(outputs["requirements_sha256"], r"^[0-9a-f]{64}$")

    def test_an_explicit_commit_is_used_as_is(self):
        result = self.resolve(self.first)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("django==5\n",
                         (self.checkout / "build/sefaria-requirements/requirements.txt").read_text())

    def test_a_symbolic_ref_is_rejected(self):
        result = self.resolve("master")
        self.assertEqual(2, result.returncode)
        self.assertFalse((self.checkout / "build").exists())

    def test_an_unfetchable_requirements_file_fails_without_staging_anything(self):
        self.env["SEFARIA_PROJECT_RAW_BASE"] = f"file://{self.tmp / 'nowhere'}"
        _stub(self.bin, "sleep", "exit 0\n")  # skip the retry back-off
        result = self.resolve(self.first)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((self.checkout / "build/sefaria-requirements/requirements.txt").exists())
        self.assertFalse((self.checkout / "build/sefaria-ref/SEFARIA_PROJECT_REF").exists())


class BuildContextTest(unittest.TestCase):
    def test_the_baked_input_directories_always_exist_and_never_commit_their_payload(self):
        for name in ("sefaria-requirements", "sefaria-ref"):
            ignore = ROOT / "build" / name / ".gitignore"
            self.assertTrue(ignore.is_file(), ignore)
            lines = [line for line in ignore.read_text().splitlines() if line and not line.startswith("#")]
            self.assertEqual(["*", "!.gitignore"], lines)
        dockerignore = (ROOT / ".dockerignore").read_text().splitlines()
        self.assertFalse([line for line in dockerignore if line.strip().rstrip("/") in ("build", "build/*")])


if __name__ == "__main__":
    unittest.main()

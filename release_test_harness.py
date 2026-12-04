"""Shared scaffolding for test_publish_release.py and test_release_checkpoint.py.

A temporary "runner": a workspace holding copies of the release tooling, a
stateful fake `gh` (fake_gh.py) on PATH, and helpers that run one workflow
step the way GitHub does (`bash --noprofile --norc -eo pipefail`, a fresh
GITHUB_OUTPUT file per step).  The steps are driven with the same commands
and environment names the workflows use; test_release_workflow_contract.py
pins the workflows to those commands.  Not a test module.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import fake_gh

HERE = Path(__file__).resolve().parent
TOOLING = ("release_contract.py", "downstream_intent.py", "resolve_release_chain_head.py",
           "publish_release.sh", "release_checkpoint.py", "22_generate_changelog.sh",
           "generate_changelog.py")

REPO = "o/r"
TARGET = "0123456789abcdef0123456789abcdef01234567"
PREV_TAG = "2026-11-26_17-15-45846886986-1"
RUN_ID = 47136540548
RUN_ATTEMPT = 1
TAG = f"2026-12-03_17-18-{RUN_ID}-{RUN_ATTEMPT}"
RUN_TITLE = "Sefaria immutable export orchestration=weekly:900:1"
ORCHESTRATION = "weekly:900:1"


def sha(n: int) -> str:
    return f"{n:064x}"


def manifest_text(entries: dict[str, str]) -> str:
    return "".join(f"{digest}  {path}\n" for path, digest in sorted(entries.items()))


OLD_MANIFEST = {"./json/Tanakh/Genesis/merged.json": sha(1)}
OLD_TITLES = {"Genesis": "בראשית"}
NEW_MANIFEST = {
    "./json/Tanakh/Genesis/merged.json": sha(1),
    "./json/Musar/Fresh/merged.json": sha(9),
    # A new edition whose exact title lives only inside the export file: the
    # changelog reads it from exports/, so it proves exports/ was present.
    "./json/Musar/Fresh/Some_Edition.json": sha(10),
}
NEW_TITLES = {"Genesis": "בראשית", "Fresh": "חדש"}


def write_exports(directory: Path) -> None:
    def put(relative: str, value) -> None:
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    put("json/Tanakh/Genesis/merged.json", {"title": "Genesis", "heTitle": "בראשית", "text": []})
    put("json/Musar/Fresh/merged.json", {"title": "Fresh", "heTitle": "חדש", "text": []})
    put("json/Musar/Fresh/Some_Edition.json", {"versionTitle": "Some (Exact) Edition"})
    put("schemas/Genesis.json", {"title": "Genesis", "heTitle": "בראשית", "heCategories": ["תנ\"ך"]})
    put("schemas/Fresh.json", {"title": "Fresh", "heTitle": "חדש", "heCategories": ["מוסר"]})


_ARCHIVE: list[bytes] = []


def export_archive() -> bytes:
    """The export tree as a tar.zst, byte-identical every time it is asked for
    (fixed order, times and owners), so two simulated runs of one export
    carry the same archive."""
    if not _ARCHIVE:
        import io
        import tarfile
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory) / "exports"
            write_exports(tree)
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as tar:
                for path in sorted(tree.rglob("*")):
                    info = tar.gettarinfo(str(path), arcname="./" + path.relative_to(tree).as_posix())
                    info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
                    if path.is_file():
                        with path.open("rb") as handle:
                            tar.addfile(info, handle)
                    else:
                        tar.addfile(info)
            _ARCHIVE.append(subprocess.run(["zstd", "-q", "-3", "-c"], input=buffer.getvalue(),
                                           capture_output=True, check=True).stdout)
    return _ARCHIVE[0]


def tool_works(command: list[str]) -> bool:
    try:
        return subprocess.run(command, capture_output=True).returncode == 0
    except OSError:
        return False


class Runner:
    """One fake GitHub (releases + Actions API) shared by any number of workspaces."""

    def __init__(self, root: Path):
        self.root = root
        self.gh_root = root / "gh"
        fake_gh.init(self.gh_root, REPO)
        self.bin = root / "bin"
        self.bin.mkdir()
        self._script(self.bin / "gh", f'exec "{sys.executable}" "{HERE / "fake_gh.py"}" "$@"\n')
        # GNU coreutils on the runner; shims only where this host lacks them.
        if not tool_works(["stat", "-c", "%s", "/dev/null"]):
            gstat = shutil.which("gstat")
            body = (f'exec "{gstat}" "$@"\n' if gstat else
                    f'[ "$1" = -c ] && [ "$2" = %s ] || exit 9\n'
                    f'exec "{sys.executable}" -c "import os,sys; print(os.stat(sys.argv[1]).st_size)" "$3"\n')
            self._script(self.bin / "stat", body)
        self.archive_bytes = b""

    @staticmethod
    def _script(path: Path, body: str) -> None:
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(0o755)

    # -- fake GitHub state -------------------------------------------------
    def state(self) -> dict:
        return json.loads((self.gh_root / "state.json").read_text())

    def save(self, state: dict) -> None:
        (self.gh_root / "state.json").write_text(json.dumps(state, indent=1, sort_keys=True))

    def calls(self) -> list[list[str]]:
        log = self.gh_root / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def reset_calls(self) -> None:
        (self.gh_root / "calls.jsonl").unlink(missing_ok=True)

    def fault(self, **faults) -> None:
        state = self.state()
        state["faults"] = faults
        self.save(state)

    def blob(self, asset_id: int) -> bytes:
        return (self.gh_root / "blobs" / str(asset_id)).read_bytes()

    def releases(self, tag: str) -> list[dict]:
        return [r for r in self.state()["releases"] if r["tag"] == tag]

    def release_files(self, tag: str) -> dict[str, bytes]:
        (release,) = self.releases(tag)
        return {a["name"]: self.blob(a["id"]) for a in release["assets"]}

    def publish_previous(self, tag: str = PREV_TAG, previous: tuple[str, str] | None = None,
                         manifest: dict | None = None, titles: dict | None = None,
                         run_id: int = 45846886986) -> str:
        """A published, contract-valid release; returns its metadata sha256."""
        work = self.root / f"published-{tag}"
        work.mkdir()
        files = {
            f"sefaria-exports-{tag}.tar.zst": f"archive of {tag}".encode(),
            "manifest.txt": manifest_text(OLD_MANIFEST if manifest is None else manifest).encode(),
            "titles.json": json.dumps(OLD_TITLES if titles is None else titles, ensure_ascii=False).encode(),
            "changelog_diff.json": json.dumps({"old_tag": previous[0] if previous else "",
                                               "new_tag": tag}).encode(),
        }
        for name, data in files.items():
            (work / name).write_bytes(data)
        args = [sys.executable, str(HERE / "release_contract.py"), "build", "--tag", tag,
                "--run-id", str(run_id), "--run-attempt", "1", "--source-commit", TARGET,
                "--archive-part", str(work / f"sefaria-exports-{tag}.tar.zst"),
                "--manifest", str(work / "manifest.txt"), "--titles", str(work / "titles.json"),
                "--changelog", str(work / "changelog_diff.json"),
                "--output", str(work / "release_metadata.json")]
        if previous:
            args += ["--previous-tag", previous[0], "--previous-metadata-sha256", previous[1]]
        digest = subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()
        files["release_metadata.json"] = (work / "release_metadata.json").read_bytes()
        files["CHANGELOG.md"] = b"display"
        state = self.state()
        fake_gh.add_release(self.gh_root, state, tag, TARGET, files)
        self.save(state)
        return digest

    def set_run(self, conclusions: dict[str, str], *, run_id: int = RUN_ID, attempt: int = RUN_ATTEMPT,
                **overrides) -> None:
        run = {"id": run_id, "run_attempt": attempt, "repository": {"full_name": REPO},
               "head_repository": {"full_name": REPO}, "path": ".github/workflows/release.yml",
               "event": "workflow_dispatch", "status": "completed", "conclusion": "failure",
               "head_sha": TARGET, "display_title": RUN_TITLE}
        run.update(overrides)
        state = self.state()
        state["runs"][str(run_id)] = run
        state["attempts"][f"{run_id}/{attempt}"] = run
        state["jobs"][f"{run_id}/{attempt}"] = {"total_count": 1, "jobs": [{
            "name": "export_release",
            "steps": [{"name": name, "conclusion": value} for name, value in conclusions.items()],
        }]}
        self.save(state)

    # -- workspaces and steps ----------------------------------------------
    def workspace(self, name: str, tooling_dir: Path = HERE) -> Path:
        ws = self.root / name
        ws.mkdir()
        for file in TOOLING:
            if (tooling_dir / file).exists():
                shutil.copy2(tooling_dir / file, ws / file)
        return ws

    def place_export(self, ws: Path) -> None:
        """What `Collect required release inputs` leaves in the workspace."""
        write_exports(ws / "exports")
        (ws / "manifest.txt").write_text(manifest_text(NEW_MANIFEST), encoding="utf-8")
        (ws / "titles.json").write_text(json.dumps(NEW_TITLES, ensure_ascii=False), encoding="utf-8")
        archive = ws / f"sefaria-exports-{TAG}.tar.zst"
        archive.write_bytes(export_archive())
        self.archive_bytes = archive.read_bytes()

    def env(self, ws: Path, extra: dict[str, str]) -> dict[str, str]:
        missing = (self.root / "no-such-list").as_uri()
        return {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_STATE": str(self.gh_root),
            "GH_TOKEN": "fake",
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_WORKSPACE": str(ws),
            # Display-only blacklists: unreachable, deterministically.
            "BOOKS_BLACKLIST_URL": missing, "AUTHORS_BLACKLIST_URL": missing,
            "VERSIONS_BLACKLIST_URL": missing,
            **extra,
        }

    def step(self, ws: Path, script: str, **env: str) -> tuple[int, dict[str, str], str]:
        """One `shell: bash` step: returns (exit code, its outputs, its log)."""
        output = ws.parent / f".{ws.name}-github-output"
        output.write_text("")
        body = ws.parent / f".{ws.name}-step.sh"
        body.write_text(script)
        completed = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(body)],
            cwd=ws, env=self.env(ws, {"GITHUB_OUTPUT": str(output), **env}),
            capture_output=True, text=True)
        outputs = {}
        for line in output.read_text().splitlines():
            key, _, value = line.partition("=")
            outputs[key] = value
        return completed.returncode, outputs, completed.stdout + completed.stderr


def describe_tree(root: Path, skip: tuple[str, ...] = ()) -> dict[str, str]:
    out = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_file() and not relative.startswith(skip) and "__pycache__" not in relative:
            out[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


# ---------------------------------------------------------------------------
# Running a workflow file's own steps
# ---------------------------------------------------------------------------
#
# The tests below do not restate the workflows: they read the step list of
# release.yml / publish-recovery.yml, evaluate each step's `if:`, `env:` and
# `${{ }}` the way Actions does for the small expression subset these files
# use, and execute the `run:` blocks with bash.  Steps that need Docker, a
# runner or the network (checkout, image build, export, artifact transfer,
# forum, downstream dispatch) are replaced by handlers.

import re

STEP_START = "      - name: "
TOKEN = re.compile(
    r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<op>==|!=|&&|\|\||!|\(|\))"
    r"|(?P<call>(?:failure|always|success|cancelled)\(\))|(?P<bool>true|false)(?![\w.-])"
    r"|(?P<num>[0-9]+)(?![\w.-])|(?P<path>[A-Za-z_][\w-]*(?:\.[\w-]+)*))")
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


def unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_steps(text: str) -> list[dict]:
    lines = text.splitlines()
    i = lines.index("    steps:") + 1
    steps, current = [], None
    while i < len(lines):
        line = lines[i]
        if line.startswith(STEP_START):
            current = {"name": line[len(STEP_START):], "env": {}, "with": {}}
            steps.append(current)
            i += 1
            continue
        stripped = line.strip()
        if current is None or not stripped or stripped.startswith("#") \
                or not line.startswith("        ") or line.startswith("         "):
            i += 1
            continue
        key, _, value = stripped.partition(":")
        value = value.strip()
        i += 1
        if key in ("env", "with"):
            while i < len(lines) and (lines[i].startswith("          ") or not lines[i].strip()):
                entry = lines[i].strip()
                if entry and not entry.startswith("#") and ":" in entry:
                    name, _, raw = entry.partition(":")
                    current[key][name.strip()] = unquote(raw.strip())
                i += 1
        elif key == "run" and value == "|":
            block = []
            while i < len(lines) and (lines[i].startswith("          ") or not lines[i].strip()):
                block.append(lines[i][10:])
                i += 1
            current["run"] = "\n".join(block).rstrip("\n") + "\n"
        else:
            current[key] = value
    return steps


def step_named(steps: list[dict], name: str) -> dict:
    (step,) = [s for s in steps if s["name"] == name]
    return step


class WorkflowRun:
    """One job of one workflow file, executed step by step in a workspace."""

    def __init__(self, runner: Runner, workflow: str, ws: Path, *, github: dict, inputs: dict,
                 handlers: dict, run_for_real: set[str], hooks: dict | None = None,
                 text: str | None = None):
        self.runner, self.ws = runner, ws
        if text is None:
            text = (HERE / workflow).read_text(encoding="utf-8")
        self.steps = parse_steps(text)
        self.context = {"github": github, "inputs": inputs,
                        "secrets": {"PIPELINE_TOKEN": "fake", "USER_NAME": "u", "PASSWORD": "p"},
                        "steps": {}}
        self.handlers, self.run_for_real, self.hooks = handlers, run_for_real, hooks or {}
        self.failed = False
        self.log: list[tuple[str, str]] = []   # (step name, outcome)
        self.output: dict[str, str] = {}       # step name -> its log

    # -- expressions ---------------------------------------------------------
    def lookup(self, path: str):
        value = self.context
        for part in path.split("."):
            if not isinstance(value, dict):
                return ""
            if part not in value:
                return ""
            value = value[part]
        return value

    def evaluate(self, expression: str):
        python, position = [], 0
        while position < len(expression):
            match = TOKEN.match(expression, position)
            if match is None or match.end() == position:
                raise ValueError(f"unsupported expression {expression!r} at {position}")
            position = match.end()
            kind = match.lastgroup
            text = match.group(kind)
            if kind == "str":
                python.append(repr(text[1:-1].replace("''", "'")))
            elif kind == "op":
                python.append({"&&": " and ", "||": " or ", "!": " not "}.get(text, text))
            elif kind == "call":
                python.append(repr({"failure()": self.failed, "always()": True,
                                     "success()": not self.failed, "cancelled()": False}[text]))
            elif kind == "bool":
                python.append(repr(text == "true"))
            elif kind == "num":
                python.append(text)
            else:
                python.append(repr(self.lookup(text)))
        return eval("".join(python), {"__builtins__": {}}, {})  # noqa: S307 - our own tokens only

    @staticmethod
    def render(value) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    def substitute(self, text: str) -> str:
        return EXPRESSION.sub(lambda m: self.render(self.evaluate(m.group(1))), text)

    def should_run(self, step: dict) -> bool:
        condition = step.get("if")
        if condition is None:
            return not self.failed
        inner = EXPRESSION.fullmatch(condition.strip())
        expression = inner.group(1) if inner else condition
        if not re.search(r"\b(failure|always|success|cancelled)\(\)", expression):
            return not self.failed and bool(self.evaluate(expression))
        return bool(self.evaluate(expression))

    # -- execution -----------------------------------------------------------
    def run(self) -> "WorkflowRun":
        for step in self.steps:
            name = step["name"]
            if name in self.hooks:
                self.hooks[name](self)
            sid = step.get("id")
            if not self.should_run(step):
                if sid:
                    self.context["steps"][sid] = {"outcome": "skipped", "outputs": {}}
                self.log.append((name, "skipped"))
                continue
            github = self.context["github"]
            # The default variables every Actions step gets from its runner.
            env = {"GITHUB_RUN_ID": str(github["run_id"]), "GITHUB_RUN_ATTEMPT": str(github["run_attempt"]),
                   "GITHUB_SHA": github["sha"], "GITHUB_REPOSITORY": github["repository"]}
            env.update({key: self.substitute(value) for key, value in step["env"].items()})
            if name in self.handlers:
                code, outputs = self.handlers[name](self, step, env)
                text = ""
            elif name in self.run_for_real:
                code, outputs, text = self.runner.step(self.ws, self.substitute(step["run"]), **env)
            else:
                code, outputs, text = 0, {}, ""
            self.output[name] = text
            outcome = "success" if code == 0 else "failure"
            if sid:
                self.context["steps"][sid] = {"outcome": outcome, "outputs": outputs}
            self.log.append((name, outcome))
            if code != 0 and step.get("continue-on-error") != "true":
                self.failed = True
        return self

    def outcome(self, name: str) -> str:
        return dict(self.log)[name]

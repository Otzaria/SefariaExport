import re
import subprocess
import unittest
from pathlib import Path

# `uses:` as a YAML key, with the trailing text kept so the `# vX.Y.Z` comment
# that documents a SHA pin can be checked.  A `#` comment line cannot match,
# because the key has to be the first thing on the line.
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>\S+)(?P<trailer>.*)$")

# GitHub's own actions are trusted differently from everyone else's, and this
# repo pins them by major tag so they keep receiving security fixes.
FIRST_PARTY_OWNERS = frozenset({"actions", "github"})


class ReleaseWorkflowContractTest(unittest.TestCase):
    def test_link_visibility_contract_runs_in_release_validation(self):
        root = Path(__file__).resolve().parent
        for relative in (".github/workflows/release.yml", ".github/workflows/reconcile-downstream.yml",
                         ".github/workflows/publish-recovery.yml"):
            workflow = (root / relative).read_text(encoding="utf-8")
            self.assertIn("test_link_visibility.py", workflow, relative)

    def test_legacy_release_mutators_fail_closed(self):
        root = Path(__file__).resolve().parent
        for name in ("20_create_or_update_release.sh", "21_upload_release_assets.sh"):
            result = subprocess.run(
                ["bash", str(root / name)], text=True, capture_output=True, check=False
            )
            self.assertNotEqual(0, result.returncode)
            self.assertIn(".github/workflows/release.yml", result.stderr)

    def test_display_assets_are_compared_after_remote_download(self):
        root = Path(__file__).resolve().parent
        script = (root / "publish_release.sh").read_text(encoding="utf-8")
        verify = script[script.index("\nverify() {"):script.index("\npublish() {")]
        self.assertIn("for display_asset in CHANGELOG.md forum_changelog_diff.json", verify)
        self.assertIn('cmp "$display_asset" "release-verification/$display_asset"', verify)
        self.assertLess(verify.index('gh release download "$TAG" --dir release-verification'),
                        verify.index('cmp "$display_asset"'))

    def test_free_disk_space_action_is_pinned_to_a_full_commit(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn(
            "jlumbroso/free-disk-space@54081f138730dfa15788a46383842cd2f914a1be",
            workflow,
        )
        self.assertNotIn("jlumbroso/free-disk-space@main", workflow)

    def test_every_third_party_action_in_every_workflow_is_pinned_to_a_commit(self):
        """`free-disk-space` was pinned by hand, and then two `docker/*` actions
        arrived on floating majors — in the one job that holds `contents: write`
        and a token that publishes immutable releases, and that no PR check ever
        exercises.  Pin the rule instead of the instance: every workflow, every
        third-party action, a full 40-character commit plus the tag it came
        from, and `actions/*` on a major tag."""
        root = Path(__file__).resolve().parent
        workflows = sorted((root / ".github/workflows").glob("*.y*ml"))
        self.assertTrue(workflows, "no workflows found to scan")
        third_party, first_party = [], []
        for path in workflows:
            lines = path.read_text(encoding="utf-8").splitlines()
            for number, line in enumerate(lines, 1):
                match = USES_LINE.match(line)
                if match is None:
                    continue
                ref = match.group("ref")
                where = f"{path.name}:{number}: {line.strip()}"
                # Actions living in this repository, and raw images, are not a
                # third-party supply chain.
                if ref.startswith(("./", ".\\", "docker://")):
                    continue
                self.assertIn("@", ref, where)
                action, _, version = ref.partition("@")
                if action.split("/", 1)[0] in FIRST_PARTY_OWNERS:
                    first_party.append(action)
                    # A version tag or a commit — anything but a branch, which
                    # is what `@main` / `@master` would be.
                    self.assertRegex(version, r"^(v\d+(\.\d+){0,2}|[0-9a-f]{40})$", where)
                    continue
                third_party.append(action)
                self.assertRegex(version, r"^[0-9a-f]{40}$", where)
                # A bare 40-character SHA is unreadable, so the convention
                # carries the tag it was resolved from next to it.
                self.assertRegex(match.group("trailer"), r"#\s*v\d+\.\d+\.\d+", where)
        # Every assertion above is inside the loop, so a regex that stopped
        # matching would make this test pass while checking nothing.
        self.assertGreaterEqual(len(third_party), 3, third_party)
        self.assertGreaterEqual(len(first_party), 4, first_party)

    def test_the_docker_actions_are_pinned_to_what_their_major_tags_resolved_to(self):
        """`docker/setup-buildx-action@v4` was v4.3.0 and
        `docker/build-push-action@v7` was v7.3.0 when these were pinned, so the
        pin changed nothing about what runs — it only stopped the tags moving
        underneath a job with `contents: write`."""
        root = Path(__file__).resolve().parent
        for relative in (".github/workflows/release.yml",
                         ".github/workflows/docker-build.yml"):
            workflow = (root / relative).read_text(encoding="utf-8")
            self.assertIn(
                "docker/setup-buildx-action@37fe631027851001ddb9b187196cc803df7f5f0e",
                workflow, relative)
            self.assertIn(
                "docker/build-push-action@53b7df96c91f9c12dcc8a07bcb9ccacbed38856a",
                workflow, relative)
            self.assertNotIn("docker/setup-buildx-action@v", workflow, relative)
            self.assertNotIn("docker/build-push-action@v", workflow, relative)

    def test_the_image_is_built_on_pull_requests_against_the_release_context(self):
        """release.yml is `workflow_dispatch` only, so a commit that changed the
        base OS, the interpreter provisioning and the package set reached a
        green PR with zero build coverage.  A PR build is worthless if it drifts
        from the build the weekly runs, so the two are pinned together."""
        root = Path(__file__).resolve().parent
        build = (root / ".github/workflows/docker-build.yml").read_text(encoding="utf-8")
        release = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        # Every needle below is a whole line, newline to newline, at its real
        # indentation.  Unanchored, `assertIn` is satisfied by any superstring:
        # `file: Dockerfile.ci`, `timeout-minutes: 400` and `contents: read-all`
        # all contain the shorter needle, and a `#` comment can contain any of
        # them, so the drift these assertions exist to catch would pass.
        self.assertIn("\n  pull_request:\n", build)
        self.assertIn("\npermissions:\n  contents: read\n", build)
        self.assertIn("\nconcurrency:\n", build)
        self.assertIn("\n    timeout-minutes: 40\n", build)
        # Coverage, not delivery: nothing is published and nothing is loaded.
        self.assertIn("\n          push: false\n", build)
        self.assertIn("\n          load: false\n", build)
        # The same build inputs release.yml uses.  Neither file passes
        # `build-args` or selects a `target`, and if one ever starts, both have
        # to.
        for shared in ("\n          context: .\n", "\n          file: Dockerfile\n"):
            self.assertIn(shared, build, shared)
            self.assertIn(shared, release, shared)
        for absent in ("\n          build-args:", "\n          target:"):
            self.assertNotIn(absent, build, absent)
            self.assertNotIn(absent, release, absent)
        # Path-filtered to the Dockerfile's build inputs: the Dockerfile, what
        # the context excludes, and the `COPY *.sh *.py ./` list.
        for filtered in ("\n      - Dockerfile\n", "\n      - .dockerignore\n",
                         "\n      - '*.sh'\n", "\n      - '*.py'\n"):
            self.assertIn(filtered, build, filtered)

    def test_the_export_report_leaves_the_runner_when_the_run_fails(self):
        """The write-failure gate in run_exports.py returns non-zero before
        17_build_combined_archive.sh runs, and the archive is the only thing
        that normally carries export_report.json off the runner — so on the one
        run where the report matters most it used to be unreachable, while the
        gate's own message pointed at its path."""
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        exporter = (root / "run_exports.py").read_text(encoding="utf-8")
        compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
        upload = "- name: Upload the export report when the run fails"
        start = workflow.index(upload)
        step = workflow[start:workflow.index("- name: Replay every mongod warning and error")]
        self.assertIn("if: failure()", step)
        self.assertIn("uses: actions/upload-artifact@", step)
        self.assertIn("if-no-files-found: ignore", step)
        self.assertIn("retention-days: 7", step)
        # The path is only correct because of these three facts together.
        self.assertIn("path: exports/metadata/export_report.json", step)
        self.assertIn('EXPORT_REPORT_DIRNAME = "metadata"', exporter)
        self.assertIn('EXPORT_REPORT_FILENAME = "export_report.json"', exporter)
        self.assertIn("./exports:/app/exports", compose)
        # It can only upload what the export step produced.
        self.assertLess(
            workflow.index("run: docker compose up --abort-on-container-exit"), start)

    def test_the_apt_remove_pass_stays_off(self):
        """`large-packages` freed 4.4 GiB the job never needs and cost 1,352 log
        lines, 882 of them `Package 'php-...' is not installed, so not removed`.
        Peak disk during run 33987734987 was 42G of 145G."""
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("large-packages: false", workflow)
        self.assertNotIn("large-packages: true", workflow)

    def test_mongod_is_quiet_and_never_streamed_into_the_job_log(self):
        """6,294 mongod lines / 2.51 MB — 54% of the bytes of run 33987734987 —
        and 2,208 of them were emitted after the DB was dropped, during zstd."""
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('"mongod", "--quiet"', compose)
        self.assertIn("docker compose up --abort-on-container-exit --no-attach mongodb",
                      workflow)

    def test_mongod_warnings_and_errors_are_replayed_before_teardown(self):
        """Cutting the stream must never cut the diagnostics with it."""
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        replay = "- name: Replay every mongod warning and error"
        self.assertIn(replay, workflow)
        self.assertIn('grep -E \'"s":"(W|E|F)"\'', workflow)
        # It has to read the container logs while the container still exists.
        self.assertLess(workflow.index(replay),
                        workflow.index("- name: Stop and clean up containers"))

    def test_the_mongod_replay_step_cannot_redden_a_green_job(self):
        """`shell: bash` is `bash --noprofile --norc -eo pipefail`, so errexit and
        pipefail are ON.  A clean run has no W/E/F lines, `grep` then exits 1, and
        without these guards a diagnostics step fails the whole weekly."""
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        start = workflow.index("- name: Replay every mongod warning and error")
        step = workflow[start:workflow.index("- name: Stop and clean up containers")]
        self.assertIn("set +e", step)
        self.assertIn("set +o pipefail", step)
        self.assertIn('grep -E \'"s":"(W|E|F)"\' || true', step)
        self.assertIn("exit 0", step)

    def test_export_image_is_built_once_against_a_reusable_layer_cache(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("cache-from: type=gha", workflow)
        # The cached build and the compose run have to name the same image, or
        # `up` silently rebuilds everything the cached build just produced.
        self.assertIn("tags: sefaria-exporter:local", workflow)
        self.assertIn("image: sefaria-exporter:local", compose)
        # setup-buildx-action gives buildx the docker-container driver, which
        # keeps the result out of the local daemon unless it is loaded back —
        # without this line `up` rebuilds the image the cached build produced.
        self.assertIn("load: true", workflow)
        self.assertIn("run: docker compose up --abort-on-container-exit", workflow)
        self.assertNotIn("docker compose up --build", workflow)

    def test_initial_baseline_skips_only_the_downstream_dispatch(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        script = (root / "publish_release.sh").read_text(encoding="utf-8")
        self.assertIn('--allow-initial-baseline "$ALLOW_INITIAL"', script)
        self.assertIn('echo "is_initial=$is_initial" >> "$GITHUB_OUTPUT"', script)
        self.assertIn("ALLOW_INITIAL: ${{ inputs.allow_initial_baseline }}",
                      self._step(workflow, "Resolve the exact previous immutable release"))
        self.assertIn("if: steps.previous.outputs.is_initial == 'false'", workflow)
        self.assertEqual(3, workflow.count("if: steps.previous.outputs.is_initial == 'false'"))

    def test_distinct_exports_use_the_durable_pending_queue(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("group: sefaria-export-release", workflow)
        self.assertIn("queue: max", workflow)

    def test_published_release_carries_a_durable_downstream_intent(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        script = (root / "publish_release.sh").read_text(encoding="utf-8")
        self.assertIn("python3 downstream_intent.py build", script)
        self.assertIn('intent_assets+=("$INTENT_ASSET")', script)
        self.assertIn("python3 downstream_intent.py validate", script)
        self.assertIn("run: bash ./publish_release.sh intent", workflow)
        self.assertIn(
            'python3 reconcile_downstream.py --source-repo "$SOURCE_REPO" --tag "$TAG"',
            workflow,
        )
        self.assertNotIn("for attempt in 1 2 3", workflow)

    def test_scheduled_reconciler_recovers_missing_root(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/reconcile-downstream.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", workflow)
        self.assertIn("python3 reconcile_downstream.py", workflow)
        self.assertIn("secrets.PIPELINE_TOKEN", workflow)

    def test_dead_letter_acknowledgements_are_gated_wherever_the_reconciler_runs(self):
        """The store is read on both call sites, and it fails closed, so the
        gate that proves it parses has to precede the reconciler in both."""
        root = Path(__file__).resolve().parent
        self.assertTrue((root / "acknowledged_dead_letters.json").is_file())
        for relative in (".github/workflows/release.yml", ".github/workflows/reconcile-downstream.yml",
                         ".github/workflows/publish-recovery.yml"):
            workflow = (root / relative).read_text(encoding="utf-8")
            self.assertIn("test_dead_letter_acknowledgements.py", workflow, relative)
            self.assertLess(
                workflow.index("test_dead_letter_acknowledgements.py"),
                workflow.index("python3 reconcile_downstream.py"),
                relative,
            )

    def test_weekly_dispatch_has_an_exact_adoptable_identity(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("orchestration_id:", workflow)
        self.assertIn("Sefaria immutable export orchestration=${{ inputs.orchestration_id", workflow)
        self.assertIn("^weekly:[1-9][0-9]*:[1-9][0-9]*$", workflow)

    # --- issue #8: E01/E02/E08/E09/E10 -------------------------------------

    @staticmethod
    def _step(workflow, name):
        """The text of one step: from its `- name:` line to the next step."""
        start = workflow.index(f"- name: {name}\n")
        following = workflow.find("\n      - name: ", start + 1)
        return workflow[start:] if following == -1 else workflow[start:following]

    def test_disk_cleanup_runs_only_below_a_measured_threshold(self):
        """Run 47136540548 started with 87 GiB free and still spent 1:43 in
        free-disk-space.  The space is measured first, the cleanup is gated on
        it, and a runner that is still short afterwards fails before any
        expensive work rather than half way through the dump."""
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        measure = workflow.index("- name: Measure free disk space before any cleanup\n")
        cleanup = workflow.index("- name: Free disk space on runner\n")
        minimum = workflow.index("- name: Require the minimum free disk space\n")
        checkout = workflow.index("- name: Checkout exact exporter commit\n")
        self.assertLess(measure, cleanup)
        self.assertLess(cleanup, minimum)
        self.assertLess(minimum, checkout)
        self.assertIn("if: steps.disk.outputs.needs_cleanup == 'true'",
                      self._step(workflow, "Free disk space on runner"))
        skip = int(re.search(r"\n  DISK_SKIP_CLEANUP_GIB: '(\d+)'\n", workflow).group(1))
        hard = int(re.search(r"\n  DISK_HARD_MIN_GIB: '(\d+)'\n", workflow).group(1))
        # Job footprint measured at ~13 GiB in run 33987734987 (estimated ~16
        # now); the hard floor must sit above it and the skip threshold above that.
        self.assertGreaterEqual(hard, 16)
        self.assertGreater(skip, hard)
        floor = self._step(workflow, "Require the minimum free disk space")
        self.assertIn("(( avail_gib < DISK_HARD_MIN_GIB ))", floor)
        self.assertIn("exit 1", floor)
        self.assertNotIn("continue-on-error", floor)

    def test_release_tooling_is_installed_once(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        install = "python3 -m pip install --quiet requests beautifulsoup4 pyluach tzdata"
        self.assertEqual(1, workflow.count(install))
        self.assertLess(workflow.index(install), workflow.index("bash ./22_generate_changelog.sh"))

    def test_the_upstream_commit_is_resolved_once_before_the_build(self):
        """The image bakes the requirements of one commit and the container must
        check out that same commit; resolving twice could straddle a push."""
        root = Path(__file__).resolve().parent
        release = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        build = (root / ".github/workflows/docker-build.yml").read_text(encoding="utf-8")
        for workflow in (release, build):
            self.assertEqual(1, workflow.count("run: bash ./resolve_sefaria_project_ref.sh"))
            self.assertLess(workflow.index("run: bash ./resolve_sefaria_project_ref.sh"),
                            workflow.index("uses: docker/build-push-action@"))
        export = self._step(release, "Run export pipeline via Docker Compose")
        self.assertIn("SEFARIA_PROJECT_REF: ${{ steps.sefaria.outputs.ref }}", export)
        self.assertIn("EXPORTER_COMMIT: ${{ github.sha }}", export)
        self.assertIn("EXPORTER_IMAGE_ID: ${{ steps.build.outputs.imageid }}", export)
        self.assertIn("id: sefaria", self._step(release, "Resolve the Sefaria-Project commit to build and export"))
        self.assertIn("id: build", self._step(release, "Build the exporter image with a shared layer cache"))

    def test_the_layer_cache_never_fails_the_job_and_pull_requests_never_write_it(self):
        root = Path(__file__).resolve().parent
        release = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        build = (root / ".github/workflows/docker-build.yml").read_text(encoding="utf-8")
        self.assertIn("\n          cache-from: type=gha\n", release)
        self.assertIn("\n          cache-to: type=gha,mode=max,ignore-error=true\n", release)
        self.assertIn("\n          cache-from: type=gha\n", build)
        self.assertNotIn("cache-to:", build)
        # No new token scope crept in for a registry cache.
        self.assertIn("\npermissions:\n  contents: write\n", release)
        permissions = release[release.index("\npermissions:\n"):release.index("\nconcurrency:\n")]
        self.assertNotIn("packages:", permissions)

    def test_the_base_image_is_pinned_by_digest(self):
        """6 of 14 weeklies (2026-10-09..12-03) rebuilt every layer because
        `ubuntu:24.04` had been republished; the cache import itself never
        failed."""
        root = Path(__file__).resolve().parent
        dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(dockerfile, r"\nARG BASE_IMAGE=ubuntu:24\.04@sha256:[0-9a-f]{64}\n")
        froms = re.findall(r"^FROM .*$", dockerfile, re.MULTILINE)
        self.assertEqual(["FROM ${BASE_IMAGE}"], froms)

    def test_dependencies_are_baked_above_the_scripts_and_keyed_on_requirements_only(self):
        root = Path(__file__).resolve().parent
        dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
        requirements = dockerfile.index("COPY build/sefaria-requirements/ /opt/sefaria-build/requirements/")
        bake = dockerfile.index("bash ./07_pip_install_requirements.sh requirements")
        marker = dockerfile.index('cp requirements/requirements.txt "$VIRTUAL_ENV/.sefaria-requirements.txt"')
        ref = dockerfile.index("COPY build/sefaria-ref/ /opt/sefaria-build/ref/")
        scripts = dockerfile.index("COPY *.sh *.py ./")
        self.assertLess(requirements, bake)
        self.assertLess(bake, marker)
        # The SHA moves on nearly every upstream push; requirements rarely.
        self.assertLess(marker, ref)
        # Editing a pipeline script must not reinstall the venv.
        self.assertLess(ref, scripts)
        self.assertIn("bash ./08_fallback_built_google_re2.sh requirements", dockerfile)

    def test_every_numbered_step_runs_under_the_accounting_wrapper(self):
        root = Path(__file__).resolve().parent
        entrypoint = (root / "entrypoint.sh").read_text(encoding="utf-8")
        invocations = re.findall(r"^(.*?)\./(\d\d[a-z]?_[A-Za-z0-9_]+\.sh)", entrypoint, re.MULTILINE)
        self.assertGreaterEqual(len(invocations), 18)
        for prefix, script in invocations:
            name = re.escape(script.removesuffix(".sh"))
            self.assertRegex(prefix.strip(),
                             rf'^(run_step {name}|python3 "\$PERF_PY" step --name {name} --)$', script)
        self.assertIn("trap finish EXIT", entrypoint)
        self.assertIn('export PERF_DIR="${PERF_DIR:-$APP_DIR/output/performance}"', entrypoint)
        self.assertIn('export PROVENANCE_DIR="${PROVENANCE_DIR:-$APP_DIR/output/provenance}"', entrypoint)
        self.assertNotRegex(entrypoint, r"PERF_DIR=\S*exports")

    def test_performance_and_provenance_leave_the_runner_on_every_outcome(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        summary = self._step(workflow, "Summarize performance")
        upload = self._step(workflow, "Upload performance report and provenance")
        for step in (summary, upload):
            self.assertIn("if: always()", step)
            # Diagnostics after publish: they must never redden a published run.
            self.assertIn("continue-on-error: true", step)
        self.assertIn('>> "$GITHUB_STEP_SUMMARY"', summary)
        self.assertIn("python3 perf_report.py summary", summary)
        self.assertIn("uses: actions/upload-artifact@", upload)
        self.assertIn("output/performance/", upload)
        self.assertIn("output/provenance/", upload)
        self.assertNotIn("exports", upload)
        # Last, so every host-side step (upload, read-back, publish, dispatch)
        # has finished and its timing is in the job's step list.
        self.assertGreater(workflow.index("- name: Summarize performance"),
                           workflow.index("- name: Dispatch exact manual-link synchronization"))
        self.assertGreater(workflow.index("- name: Upload performance report and provenance"),
                           workflow.index("- name: Summarize performance"))
        # The job-steps API needs exactly this, and nothing broader.
        self.assertIn("\npermissions:\n  contents: write\n", workflow)
        self.assertIn("\n  actions: read\n", workflow)

    def test_build_inputs_are_recorded_without_risking_the_job(self):
        root = Path(__file__).resolve().parent
        workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
        step = self._step(workflow, "Record the build inputs")
        self.assertIn("continue-on-error: true", step)
        self.assertIn("output/provenance/build_inputs.json", step)
        self.assertLess(workflow.index("- name: Record the build inputs"),
                        workflow.index("- name: Run export pipeline via Docker Compose"))

    # --- issue #8: E15, publish checkpoint and recovery ------------------

    PUBLISH_STEPS = (
        ("Resolve the exact previous immutable release", "resolve-previous"),
        ("Build canonical release metadata", "metadata"),
        ("Build immutable downstream intent", "intent"),
        ("Create draft and upload immutable assets", "upload"),
        ("Download and verify every uploaded asset", "verify"),
        ("Publish verified release last", "publish"),
    )

    @staticmethod
    def _read(relative):
        return (Path(__file__).resolve().parent / relative).read_text(encoding="utf-8")

    def test_the_previous_head_metadata_comes_from_the_resolver_itself(self):
        """Task: the resolver writes the verified head bytes; the second
        download is gone, every check on the file is kept."""
        script = self._read("publish_release.sh")
        block = script[script.index("\nresolve_previous() {"):script.index("\nmetadata() {")]
        self.assertIn("--head-metadata-dir previous-release", block)
        self.assertNotIn("gh release download", block)
        self.assertNotIn("mkdir previous-release", block)
        self.assertIn('metadata_sha="$(python3 release_contract.py validate --metadata '
                      'previous-release/release_metadata.json)"', block)
        self.assertIn('[[ "$metadata_sha" == "$expected_metadata_sha" ]]', block)
        self.assertIn("""[[ "$(jq -r '.tag' previous-release/release_metadata.json)" == "$previous_tag" ]]""",
                      block)
        # Validated before the outputs that feed the rest of the job.
        self.assertLess(block.index("release_contract.py validate"), block.index('echo "tag=$previous_tag"'))
        # The changelog still reads it from there.
        self.assertIn("$WORKDIR/previous-release/release_metadata.json", self._read("22_generate_changelog.sh"))
        resolver = self._read("resolve_release_chain_head.py")
        self.assertIn('"--head-metadata-dir"', resolver)

    def test_release_runs_the_shared_publish_steps_in_order(self):
        workflow = self._read(".github/workflows/release.yml")
        positions = []
        for name, command in self.PUBLISH_STEPS:
            step = self._step(workflow, name)
            self.assertIn(f"run: bash ./publish_release.sh {command}\n", step + "\n", name)
            positions.append(workflow.index(f"- name: {name}\n"))
        self.assertEqual(sorted(positions), positions)
        # This run's own identity; the recovery passes the failed run's.
        metadata = self._step(workflow, "Build canonical release metadata")
        for line in ("RUN_ID: ${{ github.run_id }}", "RUN_ATTEMPT: ${{ github.run_attempt }}",
                     "SOURCE_COMMIT: ${{ github.sha }}"):
            self.assertIn(line, metadata)
        for name in ("Create draft and upload immutable assets", "Download and verify every uploaded asset",
                     "Publish verified release last"):
            self.assertIn("TARGET_SHA: ${{ github.sha }}", self._step(workflow, name), name)
        # Ids the checkpoint gates read.
        for name, sid in (("Run export pipeline via Docker Compose", "export"),
                          ("Collect required release inputs", "collect"),
                          ("Generate full machine changelog and filtered forum copy", "changelog"),
                          ("Create draft and upload immutable assets", "upload"),
                          ("Download and verify every uploaded asset", "verify"),
                          ("Publish verified release last", "publish")):
            self.assertIn(f"\n        id: {sid}\n", self._step(workflow, name), name)

    def test_the_forum_decisions_run_without_a_token_and_cannot_hold_the_release(self):
        """The step runs a script from another repository's moving branch, in a job that can publish."""
        commands = []
        for path, following in (("release.yml", "Build canonical release metadata"),
                                ("publish-recovery.yml", "Build canonical release metadata")):
            workflow = self._read(f".github/workflows/{path}")
            step = self._step(workflow, "Ask SeforimLibrary what enters, for the forum post")
            self.assertNotIn("env:", step, path)
            self.assertNotIn("token", step.split("run:")[1].lower(), path)
            self.assertIn("continue-on-error: true", step, path)
            self.assertRegex(step, r"timeout-minutes: \d\d?\n")
            self.assertLess(workflow.index("- name: Generate full machine changelog"), workflow.index(step), path)
            self.assertLess(workflow.index(step), workflow.index(f"- name: {following}"), path)
            commands.append(" ".join(step.split("run: >-")[1].split("\n\n")[0].split()))
            # Neither does git hold one: every checkout drops its credentials.
            self.assertEqual(workflow.count("uses: actions/checkout@"), workflow.count("persist-credentials: false"), path)
            self.assertNotRegex(workflow.split("\n    steps:\n")[0], r"github\.token|secrets\.")
        self.assertEqual(commands[0], commands[1])
        self.assertNotIn("--without-container", commands[0])

    def test_the_publish_script_keeps_every_guard(self):
        script = self._read("publish_release.sh")
        self.assertTrue(script.startswith("#!/usr/bin/env bash\n"))
        self.assertIn("\nset -euo pipefail\n", script)
        for guard in (
            'echo "Tag $TAG already exists; immutable releases are never overwritten." >&2',
            "--draft \\\n    --target \"$TARGET_SHA\"",
            '[[ "$actual_metadata_sha" == "$EXPECTED_METADATA_SHA" ]]',
            '[[ "$remote_assets" == "$expected_assets" ]]',
            '[[ "$remote_target" == "$TARGET_SHA" ]]',
            'gh release edit "$TAG" --draft=false --latest',
            '[[ "$tag_target" == "$TARGET_SHA" ]]',
        ):
            self.assertIn(guard, script)
        # Publish last: the only edit that makes a release visible is the
        # last subcommand and nothing in upload/verify publishes.
        self.assertEqual(1, script.count("--draft=false"))
        self.assertGreater(script.index("\npublish() {"), script.index("\nverify() {"))
        code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
        # No blind retries anywhere in the publish path.
        for forbidden in ("--clobber", "for attempt", "retry", "until "):
            self.assertNotIn(forbidden, code)
        # No identity of the running workflow leaks in: the caller passes it.
        for runner_identity in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
            self.assertNotIn(runner_identity, code)

    def test_the_upload_is_bounded_above_the_slowest_upload_ever_seen(self):
        workflow = self._read(".github/workflows/release.yml")
        upload = self._step(workflow, "Create draft and upload immutable assets")
        minutes = int(re.search(r"\n        timeout-minutes: (\d+)\n", upload).group(1))
        # The slowest upload step on record took 59:10 (run 35268246765); a
        # bound below it would cut off an upload as slow as that one.
        self.assertGreater(minutes, 60)
        self.assertLess(minutes, 360)
        for name in ("Download and verify every uploaded asset", "Publish verified release last"):
            self.assertRegex(self._step(workflow, name), r"\n        timeout-minutes: \d+\n", name)
        self.assertNotIn("continue-on-error", upload)

    def test_the_checkpoint_is_saved_only_on_a_failure_after_a_successful_export(self):
        workflow = self._read(".github/workflows/release.yml")
        save = self._step(workflow, "Save the publish checkpoint")
        upload = self._step(workflow, "Upload the publish checkpoint")
        self.assertIn("\n        if: failure() && steps.export.outcome == 'success' && "
                      "steps.collect.outcome == 'success' && steps.publish.outcome != 'success'\n", save)
        self.assertIn("\n        id: checkpoint\n", save)
        self.assertIn("python3 release_checkpoint.py create", save)
        for step in ("export", "collect", "changelog", "metadata", "downstream_intent", "upload",
                     "verify", "publish"):
            self.assertIn(f'--outcome "{step}=${{{{ steps.{step}.outcome }}}}"', save)
        self.assertIn("\n        if: failure() && steps.checkpoint.outcome == 'success'\n", upload)
        self.assertIn("uses: actions/upload-artifact@", upload)
        self.assertIn("name: release-checkpoint-${{ github.run_id }}-${{ github.run_attempt }}", upload)
        self.assertIn("path: release-checkpoint/\n", upload)
        # The zst is already compressed.
        self.assertIn("compression-level: 0\n", upload)
        self.assertIn("if-no-files-found: error\n", upload)
        retention = int(re.search(r"retention-days: (\d+)", upload).group(1))
        self.assertTrue(7 <= retention <= 14, retention)
        # After every publish-side step, before the always() diagnostics, so
        # its own time is in the performance summary.
        self.assertGreater(workflow.index("- name: Save the publish checkpoint\n"),
                           workflow.index("- name: Dispatch exact manual-link synchronization\n"))
        self.assertLess(workflow.index("- name: Upload the publish checkpoint\n"),
                        workflow.index("- name: Summarize performance\n"))
        self.assertEqual("release-checkpoint", __import__("release_checkpoint").ARTIFACT_PREFIX)

    def test_recovery_is_manual_and_serialised_with_every_weekly(self):
        release = self._read(".github/workflows/release.yml")
        recovery = self._read(".github/workflows/publish-recovery.yml")
        def group(text):
            lines = text[text.index("\nconcurrency:\n") + len("\nconcurrency:\n"):].splitlines()
            block = []
            for line in lines:
                if line and not line.startswith(" "):
                    break
                if line.startswith("  ") and not line.strip().startswith("#"):
                    block.append(line)
            return block
        self.assertEqual(group(release), group(recovery))
        self.assertIn("  group: sefaria-export-release", group(recovery))
        self.assertIn("  cancel-in-progress: false", group(recovery))
        self.assertIn("  queue: max", group(recovery))
        on = recovery[recovery.index("\non:\n"):recovery.index("\npermissions:\n")]
        self.assertIn("\n  workflow_dispatch:\n", on)
        for trigger in ("schedule:", "push:", "pull_request", "workflow_run", "repository_dispatch"):
            self.assertNotIn(trigger, on)
        permissions = recovery[recovery.index("\npermissions:\n"):recovery.index("\nconcurrency:\n")]
        self.assertEqual(["  contents: write", "  actions: read"],
                         [line for line in permissions.splitlines()
                          if line.startswith("  ") and not line.strip().startswith("#")])

    def test_recovery_reads_before_it_writes_and_publishes_last(self):
        recovery = self._read(".github/workflows/publish-recovery.yml")
        order = [
            "python3 release_checkpoint.py inspect-run",
            "uses: actions/download-artifact@",
            "python3 release_checkpoint.py verify",
            "run: bash ./publish_release.sh resolve-previous",
            "python3 release_checkpoint.py check-head",
            "python3 release_checkpoint.py prepare-release",
            "bash ./22_generate_changelog.sh",
            "bash ./publish_release.sh metadata",
            "bash ./publish_release.sh intent",
            "run: bash ./publish_release.sh upload",
            "run: bash ./publish_release.sh verify",
            "cmp previous-resolution.json pre-publish/previous-resolution.json",
            "run: bash ./publish_release.sh publish",
            "python3 post_to_forum.py",
            "python3 reconcile_downstream.py",
        ]
        positions = [recovery.index(needle) for needle in order]
        self.assertEqual(sorted(positions), positions)
        for needle in order[2:]:
            self.assertEqual(1, recovery.count(needle), needle)

    def test_recovery_publishes_under_the_failed_runs_identity(self):
        recovery = self._read(".github/workflows/publish-recovery.yml")
        metadata = self._step(recovery, "Build canonical release metadata")
        for line in ("TAG: ${{ steps.checkpoint.outputs.tag }}",
                     "RUN_ID: ${{ steps.checkpoint.outputs.run_id }}",
                     "RUN_ATTEMPT: ${{ steps.checkpoint.outputs.run_attempt }}",
                     "SOURCE_COMMIT: ${{ steps.checkpoint.outputs.target_sha }}",
                     "PREVIOUS_TAG: ${{ steps.previous.outputs.tag }}",
                     "PREVIOUS_METADATA_SHA256: ${{ steps.previous.outputs.metadata_sha256 }}"):
            self.assertIn(line, metadata)
        self.assertIn("cmp release-checkpoint/release_metadata.json release_metadata.json", metadata)
        for name in ("Create draft and upload immutable assets", "Download and verify every uploaded asset",
                     "Publish verified release last"):
            step = self._step(recovery, name)
            self.assertIn("TARGET_SHA: ${{ steps.checkpoint.outputs.target_sha }}", step, name)
            self.assertIn("TAG: ${{ steps.checkpoint.outputs.tag }}", step, name)
        # Nothing in the recovery publishes under its own run or commit.
        for own in ("github.run_id", "github.run_attempt", "github.sha", "GITHUB_SHA", "GITHUB_RUN"):
            self.assertNotIn(own, recovery[recovery.index("\njobs:\n"):], own)
        download = self._step(recovery, "Download the checkpoint")
        self.assertIn("run-id: ${{ inputs.run_id }}", download)
        self.assertIn("github-token: ${{ github.token }}", download)
        self.assertIn("name: ${{ steps.run.outputs.artifact }}", download)
        verify = self._step(recovery, "Verify every checkpoint file and restore the reusable inputs")
        self.assertIn("--target-sha \"$HEAD_SHA\"", verify)
        self.assertIn("HEAD_SHA: ${{ steps.run.outputs.head_sha }}", verify)

    def test_recovery_side_effects_match_the_weekly(self):
        release = self._read(".github/workflows/release.yml")
        recovery = self._read(".github/workflows/publish-recovery.yml")
        forum = lambda text: next(line.strip() for line in text.splitlines() if "python3 post_to_forum.py" in line)
        self.assertEqual(forum(release), forum(recovery))
        self.assertIn("if: steps.checkpoint.outputs.post_to_forum == 'true'",
                      self._step(recovery, "Announce new books and new versions on the forum"))
        self.assertIn("continue-on-error: true", self._step(recovery, "Announce new books and new versions on the forum"))
        command = 'python3 reconcile_downstream.py --source-repo "$SOURCE_REPO" --tag "$TAG"'
        self.assertIn(command, self._step(recovery, "Dispatch exact manual-link synchronization"))
        self.assertIn("if: steps.checkpoint.outputs.is_initial == 'false'",
                      self._step(recovery, "Dispatch exact manual-link synchronization"))
        self.assertIn("GH_TOKEN: ${{ secrets.PIPELINE_TOKEN }}",
                      self._step(recovery, "Dispatch exact manual-link synchronization"))
        upload = self._step(recovery, "Create draft and upload immutable assets")
        self.assertEqual(self._step(release, "Create draft and upload immutable assets")
                         .split("timeout-minutes: ")[1].split("\n")[0],
                         upload.split("timeout-minutes: ")[1].split("\n")[0])


class ImageContentsContractTest(unittest.TestCase):
    def test_every_data_file_the_pipeline_reads_is_copied_into_the_image(self):
        """The `read` index set fell back to `full` on the runner because its
        JSON never reached /app: the Dockerfile copied only *.sh and *.py."""
        root = Path(__file__).resolve().parent
        dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
        import create_critical_indexes
        self.assertIn(f"COPY {create_critical_indexes.READ_COLLECTIONS_FILE_DEFAULT} ./", dockerfile)
        self.assertTrue((root / create_critical_indexes.READ_COLLECTIONS_FILE_DEFAULT).is_file())
        for workflow in ("docker-build.yml",):
            text = (root / ".github/workflows" / workflow).read_text(encoding="utf-8")
            self.assertEqual(2, text.count(f"- {create_critical_indexes.READ_COLLECTIONS_FILE_DEFAULT}"))


class RecoveryToolingContractTest(unittest.TestCase):
    def test_recovery_produces_bytes_with_the_failed_runs_own_code(self):
        """Anything the recovery still generates is published under the failed
        run's identity, so it must run that run's commit, checked out right
        after the Actions API names it and before any download or generation."""
        root = Path(__file__).resolve().parent
        text = (root / ".github/workflows/publish-recovery.yml").read_text(encoding="utf-8")
        names = re.findall(r"^      - name: (.+)$", text, flags=re.MULTILINE)
        inspect = names.index("Verify the failed run through the Actions API")
        checkout = names.index("Check out the failed run's exact exporter commit")
        self.assertEqual(checkout, inspect + 1)
        block = text.split("- name: Check out the failed run's exact exporter commit", 1)[1]
        block = block.split("\n      - name:", 1)[0]
        self.assertIn("ref: ${{ steps.run.outputs.head_sha }}", block)
        for later in ("Validate release tooling", "Download the checkpoint",
                      "Generate full machine changelog and filtered forum copy"):
            self.assertGreater(names.index(later), checkout, later)



class BaselineFetchContractTest(unittest.TestCase):
    """A shallow checkout lacks issue8_baseline.BASELINE_COMMIT; every workflow
    step that runs a differential test must fetch it first, after its checkout
    (the scheduled reconcile-downstream.yml failed on master without it)."""

    def test_every_unittest_run_that_needs_the_baseline_fetches_it_first(self):
        root = Path(__file__).resolve().parent
        needs = {path.name for path in root.glob("test_*.py")
                 if "issue8_baseline" in path.read_text(encoding="utf-8")}
        self.assertIn("test_release_contract.py", needs)
        checked = 0
        for workflow in sorted((root / ".github" / "workflows").glob("*.yml")):
            text = workflow.read_text(encoding="utf-8")
            for run in re.finditer(r"python3 -m unittest\b[^\n]*", text):
                line = run.group(0)
                tests = set(re.findall(r"test_\w+\.py", line))
                if "discover" not in line and not tests & needs:
                    continue
                checked += 1
                before = text[:run.start()]
                checkout = before.rfind("uses: actions/checkout@")
                fetch = before.rfind("python3 issue8_baseline.py")
                self.assertGreater(checkout, -1, f"{workflow.name}: {line}")
                self.assertGreater(fetch, checkout,
                                   f"{workflow.name} runs {line!r} without "
                                   "`python3 issue8_baseline.py` after its checkout")
        self.assertGreaterEqual(checked, 4)

if __name__ == "__main__":
    unittest.main()

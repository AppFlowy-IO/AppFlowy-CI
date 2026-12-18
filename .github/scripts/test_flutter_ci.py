"""Flutter runner checks: python3 -B -m unittest discover -s .github/scripts.

Requires PyYAML. Executes the actual workflow shell snippets with a stub Flutter
command; no app, cloud services, or GitHub credentials are used.
"""

import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import tempfile
import unittest

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / "workflows/flutter_ci.yaml"
MANIFEST = Path("frontend/appflowy_flutter/integration_test/desktop/cloud/ci_suites.json")
SPLIT_SUITES = [
    "workspace",
    "sharing",
    "space_permissions",
    "sidebar",
    "database",
    "timeline",
    "document",
]
LEGACY_SUITES = ["core_workspace", "sidebar", "database", "document"]


class FlutterPrerequisitesWorkflowTest(unittest.TestCase):
    def test_linux_jobs_configure_bounded_downloads_from_the_workflow_revision(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        for name in ("prepare-linux", "unit_test", "cloud_integration_test", "integration_test"):
            with self.subTest(job=name):
                steps = jobs[name]["steps"]
                checkout = next(step for step in steps if step.get("name") == "Check out the exact CI runtime tools")
                configure = next(step for step in steps if step.get("name") == "Configure Ubuntu package downloads")
                install = next(step for step in steps if step.get("name") == "Install prerequisites")
                self.assertEqual(checkout["with"]["repository"], "AppFlowy-IO/AppFlowy-CI")
                self.assertEqual(checkout["with"]["ref"], "${{ job.workflow_sha }}")
                self.assertFalse(checkout["with"]["persist-credentials"])
                guard = "runner.environment == 'github-hosted' && " if name == "unit_test" else ""
                self.assertEqual(configure["if"], guard + "runner.os == 'Linux'")
                self.assertIn(
                    checkout["with"]["path"] + "/.github/scripts/configure_flutter_apt.py",
                    configure["run"],
                )
                self.assertLess(steps.index(checkout), steps.index(configure))
                self.assertLess(steps.index(configure), steps.index(install))
                self.assertEqual(install["timeout-minutes"], 20 if name == "prepare-linux" else 10)

    def test_all_test_shards_receive_packages_from_their_own_preparation(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        prepare = jobs["prepare-linux"]
        upload = next(step for step in prepare["steps"] if step.get("id") == "apt-archives")
        self.assertEqual(upload["with"]["path"], "/var/cache/appflowy-flutter-apt/*.deb")
        self.assertEqual(upload["with"]["retention-days"], 1)
        self.assertEqual(prepare["outputs"]["linux_apt_artifact"], "${{ steps.apt-archives.outputs.artifact-id }}")
        for name in ("unit_test", "pdf_export_ui", "cloud_integration_test", "integration_test"):
            with self.subTest(job=name):
                steps = jobs[name]["steps"]
                download = next(step for step in steps if step.get("name") == "Download prepared Ubuntu packages")
                install = next(step for step in steps if step.get("name") == "Install prerequisites")
                self.assertIn("prepare-linux", jobs[name]["needs"])
                self.assertIn("needs.prepare-linux.outputs.linux_apt_artifact != ''", download["if"])
                if name == "pdf_export_ui":
                    self.assertIn("steps.pdf-ui-source.outputs.enabled == 'true'", download["if"])
                self.assertEqual(download["with"]["artifact-ids"], "${{ needs.prepare-linux.outputs.linux_apt_artifact }}")
                self.assertEqual(download["with"]["path"], "${{ runner.temp }}/flutter-apt-packages")
                self.assertTrue(download["with"]["merge-multiple"])
                self.assertTrue(download["continue-on-error"])
                self.assertLess(steps.index(download), steps.index(install))
                self.assertLess(install["run"].index("apt_fetch update"), install["run"].index("--restore"))
                self.assertLess(install["run"].index("--restore"), install["run"].index("apt_install build-essential"))

    def test_package_downloads_have_a_deadline_and_a_mirror_retry(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        for name in ("prepare-linux", "unit_test", "pdf_export_ui", "cloud_integration_test", "integration_test"):
            with self.subTest(job=name):
                install = next(step for step in jobs[name]["steps"] if step.get("name") == "Install prerequisites")
                commands = [line.strip() for line in install["run"].splitlines()]
                self.assertIn('apt_fetch() { sudo --preserve-env=GITHUB_ACTIONS,RUNNER_OS python3 "$apt_tool" --fetch "$@"; }',
                              commands)
                self.assertIn('apt_install() { apt_fetch install -y --download-only "$@" && sudo apt-get install -y "$@"; }',
                              commands)
                # Every network command goes through the bounded retry; dpkg itself is never interrupted.
                self.assertNotIn("sudo apt-get update", commands)
                self.assertFalse([line for line in commands
                                  if line.startswith(("sudo apt-get install", "sudo apt-get -y install"))
                                  and "--fix-broken" not in line])

    def test_preparation_downloads_what_only_the_test_shards_install(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]

        def requested(name):
            install = next(step for step in jobs[name]["steps"] if step.get("name") == "Install prerequisites")
            packages = set()
            for line in install["run"].replace("\\\n", " ").splitlines():
                words = shlex.split(line, comments=True)
                if words[:1] == ["apt_install"] or words[:2] == ["apt_fetch", "install"]:
                    for word in words[1:]:
                        if word in ("||", "&&"):
                            break
                        if word != "install" and not word.startswith("-"):
                            packages.add(word)
            return packages

        seeded = requested("prepare-linux")
        for name in ("unit_test", "pdf_export_ui", "cloud_integration_test", "integration_test"):
            with self.subTest(job=name):
                self.assertTrue(requested(name))
                self.assertEqual(requested(name) - seeded, set())

    def test_extending_the_shared_packages_cannot_fail_the_preparation_job(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        prepare = next(step for step in jobs["prepare-linux"]["steps"] if step.get("name") == "Install prerequisites")
        script = prepare["run"].replace("\\\n", " ")
        extension = next(line for line in script.splitlines() if "--download-only network-manager" in line)
        self.assertIn("|| echo \"::warning::", extension)


class DesktopRunnerWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        cls.prepare = jobs["prepare-linux"]
        cls.desktop = jobs["integration_test"]
        cls.selection = next(
            step
            for step in cls.prepare["steps"]
            if step.get("id") == "desktop-test-runners"
        )

    def select_runners(self, files=(), directories=()):
        with tempfile.TemporaryDirectory(prefix="desktop-ci-matrix-") as directory:
            root = Path(directory)
            tests = root / "frontend/appflowy_flutter/integration_test"
            tests.mkdir(parents=True)
            for name in files:
                target = tests / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            for name in directories:
                (tests / name).mkdir()
            output = root / "github-output"
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", self.selection["run"]],
                cwd=root,
                env={**os.environ, "GITHUB_OUTPUT": str(output)},
                capture_output=True,
                text=True,
                timeout=5,
            )
            contents = output.read_text() if output.exists() else ""
            return result, contents

    def test_new_and_old_revisions_schedule_their_existing_runners(self):
        for count in [9, 15, 16, 17]:
            with self.subTest(count=count):
                numbers = list(range(1, count + 1))
                result, output = self.select_runners(
                    [f"desktop_runner_{number}.dart" for number in reversed(numbers)]
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(output.removeprefix("runners=")), numbers)

    def test_only_top_level_numeric_runner_files_are_scheduled(self):
        result, output = self.select_runners(
            files=[
                "desktop_runner_17.dart", "desktop_runner_2.dart",
                "desktop_runner_10.dart", "desktop_runner_cloud.dart",
                "desktop_runner_0.dart", "desktop_runner_02.dart",
                "desktop_runner_7.dart.bak", "mobile_runner_1.dart",
                "nested/desktop_runner_3.dart",
            ],
            directories=["desktop_runner_4.dart"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.removeprefix("runners=")), [2, 10, 17])

    def test_missing_runners_fail_instead_of_omitting_tests(self):
        result, output = self.select_runners()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(output, "")
        self.assertIn("No desktop integration test runners found", result.stderr)

    def test_matrix_consumes_preparation_output(self):
        self.assertEqual(
            self.prepare["outputs"]["desktop_test_runners"],
            "${{ steps.desktop-test-runners.outputs.runners }}",
        )
        self.assertEqual(
            self.desktop["strategy"]["matrix"]["test_number"],
            "${{ fromJSON(needs.prepare-linux.outputs.desktop_test_runners) }}",
        )
        self.assertIn("prepare-linux", self.desktop["needs"])
        self.assertFalse(self.desktop["strategy"]["fail-fast"])


class UnitRunnerWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["unit_test"]
        cls.step = next(
            step for step in cls.job["steps"]
            if step.get("name") == "Run Flutter unit tests"
        )

    def test_every_shard_runs_and_keeps_its_logs_after_failure(self):
        count = int(self.step["env"]["APPFLOWY_DART_TEST_TOTAL_SHARDS"])
        self.assertEqual(self.job["strategy"]["matrix"]["shard"], list(range(count)))
        self.assertEqual(
            self.step["env"]["APPFLOWY_DART_TEST_SHARD_INDEX"], "${{ matrix.shard }}",
        )
        self.assertFalse(self.job["strategy"]["fail-fast"])
        upload = next(
            step for step in self.job["steps"]
            if step.get("name") == "Upload unit test output"
        )
        self.assertEqual(upload["if"], "always()")
        self.assertEqual(upload["with"]["name"],
                         "unit-test-output-${{ matrix.os }}-${{ matrix.shard }}-${{ github.run_id }}")
        self.assertCountEqual(upload["with"]["path"].splitlines(), [
            "${{ runner.temp }}/test_output.txt", "${{ runner.temp }}/unit-test-events.jsonl",
        ])
        self.assertLess(self.step["timeout-minutes"], self.job["timeout-minutes"])

    def test_streaming_logs_preserves_the_test_exit_status(self):
        for platform in ["Linux", "macOS", "Windows"]:
            for code in [0, 1, 17]:
                with self.subTest(platform=platform, code=code), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    test_dir = root / "frontend/appflowy_flutter/test"
                    test_dir.mkdir(parents=True)
                    (test_dir / "example_test.dart").touch()
                    log = root / "test_output.txt"
                    script = (
                        'cargo() { return 0; }\n'
                        'flutter() { printf "%s\\n" "$STUB_OUTPUT"; return "$STUB_EXIT"; }\n'
                        + self.step["run"]
                    )
                    result = subprocess.run(
                        ["bash", "-e", "-o", "pipefail", "-c", script],
                        cwd=root,
                        env={**os.environ, "RUNNER_OS": platform, "STUB_EXIT": str(code), "RUNNER_TEMP": directory,
                             "APPFLOWY_DART_TEST_TOTAL_SHARDS": "4",
                             "APPFLOWY_DART_TEST_SHARD_INDEX": "0",
                             "STUB_OUTPUT": "unit-test diagnostic"},
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertEqual(log.read_text(), "unit-test diagnostic\n")
                    self.assertIn("unit-test diagnostic", result.stdout)

    def test_shards_compile_disjoint_files_and_cover_the_suite_once(self):
        files = [f"test/nested/example_{i}_test.dart" for i in range(11)]
        files += ["test/space and $(false)/special_test.dart"]
        all_selected = []
        for shard in range(4):
            with self.subTest(shard=shard), tempfile.TemporaryDirectory(prefix="runner temp ") as directory:
                root = Path(directory)
                app = root / "frontend/appflowy_flutter"
                for name in files + ["test/nested/helper.dart"]:
                    path = app / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                arguments = root / "arguments"
                script = (
                    'cargo() { printf "cargo %s\\n" "$*"; }\n'
                    'flutter() { printf "%s\\0" "$@" > "$STUB_ARGS"; }\n'
                    + self.step["run"]
                )
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", script], cwd=root,
                    env={**os.environ, "RUNNER_OS": "Linux", "RUNNER_TEMP": directory,
                         "APPFLOWY_DART_TEST_TOTAL_SHARDS": "4",
                         "APPFLOWY_DART_TEST_SHARD_INDEX": str(shard),
                         "STUB_ARGS": str(arguments)},
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                args = arguments.read_bytes().decode().split("\0")[:-1]
                selected = [arg for arg in args if arg.startswith("test/")]
                self.assertEqual(selected, sorted(files)[shard::4])
                all_selected.extend(selected)
                self.assertIn("--concurrency=1", args)
                self.assertIn(f"--file-reporter=json:{root}/unit-test-events.jsonl", args)
                self.assertFalse(any(arg.startswith("--total-shards") for arg in args))
                self.assertIn("copy-from-build-to-sandbox-folder", result.stdout)
                self.assertEqual(result.stdout.count("dart_package_unit_test"), int(shard == 0))
        self.assertCountEqual(all_selected, files)

    def test_empty_shards_fail_before_flutter_can_run_the_full_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "frontend/appflowy_flutter/test").mkdir(parents=True)
            script = (
                'cargo() { return 0; }\n'
                'flutter() { echo "must not run"; }\n'
                + self.step["run"]
            )
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script], cwd=root,
                env={**os.environ, "RUNNER_OS": "Linux", "RUNNER_TEMP": directory,
                     "APPFLOWY_DART_TEST_TOTAL_SHARDS": "4",
                     "APPFLOWY_DART_TEST_SHARD_INDEX": "0"},
                capture_output=True, text=True, timeout=5,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("must not run", result.stdout)
            self.assertIn("no test files", result.stdout)

    def test_preparation_failure_stops_before_running_flutter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "frontend/appflowy_flutter").mkdir(parents=True)
            log = root / "test_output.txt"
            script = (
                'cargo() { echo "native setup failed"; return 23; }\n'
                'flutter() { echo "must not run"; }\n'
                + self.step["run"]
            )
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script], cwd=root,
                env={**os.environ, "RUNNER_OS": "Linux", "RUNNER_TEMP": directory,
                     "APPFLOWY_DART_TEST_TOTAL_SHARDS": "4",
                     "APPFLOWY_DART_TEST_SHARD_INDEX": "0"},
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(result.returncode, 23, result.stderr)
            self.assertNotIn("must not run", result.stdout)
            self.assertEqual(log.read_text(), "native setup failed\n")


class CloudRunnerWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        cls.prepare = cls.jobs["prepare-linux"]
        cls.cloud = cls.jobs["cloud_integration_test"]
        cls.selection = next(
            step
            for step in cls.prepare["steps"]
            if step.get("id") == "cloud-test-suites"
        )
        cls.test_step = next(
            step
            for step in cls.cloud["steps"]
            if step.get("name", "").startswith("Run Flutter integration tests")
        )

    def select_suites(self, manifest=None, **environment):
        with tempfile.TemporaryDirectory(prefix="cloud-ci-matrix-") as directory:
            root = Path(directory)
            if manifest is not None:
                target = root / MANIFEST
                target.parent.mkdir(parents=True)
                target.write_text(json.dumps(manifest))
            output = root / "github-output"
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", self.selection["run"]],
                cwd=root,
                env={**os.environ, **environment, "GITHUB_OUTPUT": str(output)},
                capture_output=True,
                text=True,
                timeout=5,
            )
            contents = output.read_text() if output.exists() else ""
            return result, contents

    def test_new_revisions_use_split_matrix(self):
        result, output = self.select_suites(SPLIT_SUITES)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.removeprefix("suites=")), SPLIT_SUITES)

    def test_old_revisions_keep_legacy_matrix(self):
        result, output = self.select_suites()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.removeprefix("suites=")), LEGACY_SUITES)

    def test_paired_editor_requires_immutable_inputs_and_a_declared_suite(self):
        pair = {"AUTOMATION_EDITOR_ONLY": "true", "DESKTOP_REF": "a" * 40,
                "CLOUD_SOURCE_SHA": "b" * 40, "IMAGE_RUN_ID": "135"}
        suites = ["database", "database_automations", "pdf_export"]
        for manifest, overrides, expected in [
            (suites, {}, ["database_automations"]),
            (suites, {"AUTOMATION_EDITOR_ONLY": "false", "DESKTOP_REF": "main"}, suites),
            (None, {}, None), (["database"], {}, None),
            (suites, {"DESKTOP_REF": "main"}, None),
            (suites, {"CLOUD_SOURCE_SHA": ""}, None),
            (suites, {"IMAGE_RUN_ID": "0"}, None),
        ]:
            with self.subTest(manifest=manifest, overrides=overrides):
                result, output = self.select_suites(manifest, **{**pair, **overrides})
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(output, "")
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(output.removeprefix("suites=")), expected)

    def test_only_paired_editor_requires_row_automations(self):
        steps = self.cloud["steps"]
        feature = next(step for step in steps if step.get("name") == "Enable row automations in the editor test services")
        self.assertEqual(feature["if"], "matrix.cloud_test_suite == 'database_automations'")
        self.assertIn("inputs.cloud_source_sha", feature["env"]["CLOUD_SOURCE_SHA"])
        self.assertLess(steps.index(feature), next(i for i, step in enumerate(steps) if step.get("id") == "exact-cloud"))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "env"
            for source in ("", "a" * 40):
                output.write_text("")
                subprocess.run(["bash", "-e", "-c", feature["run"]], check=True,
                               env={**os.environ, "CLOUD_SOURCE_SHA": source, "GITHUB_ENV": str(output)})
                self.assertIn("APPFLOWY_DATABASE_AUTOMATIONS_ENABLED=true", output.read_text())
                self.assertEqual("APPFLOWY_TEST_REQUIRE_ROW_AUTOMATIONS=true" in output.read_text(), bool(source))
        for job in ("pdf_export_ui", "pdf_cloud_ui_availability", "unit_test", "integration_test"):
            self.assertIn("!inputs.automation_editor_only", self.jobs[job]["if"])

    def test_workspace_webhook_policy_is_opt_in_and_checks_the_completed_switch_roundtrip(self):
        options = {"AUTOMATION_EDITOR_ONLY": "true", "DESKTOP_REF": "a" * 40,
                   "CLOUD_SOURCE_SHA": "b" * 40, "IMAGE_RUN_ID": "123", "REQUIRE_WEBHOOK_POLICY": "true"}
        manifest = ["database", "database_automations"]
        for focused, accepted in [("false", False), ("true", True)]:
            result, output = self.select_suites(manifest, **{**options, "AUTOMATION_EDITOR_ONLY": focused})
            self.assertEqual(result.returncode == 0, accepted)
            if accepted:
                self.assertEqual(json.loads(output.removeprefix("suites=")), ["database_automations"])
        feature = next(s for s in self.cloud["steps"] if s.get("name") == "Enable row automations in the editor test services")
        check = next(s for s in self.cloud["steps"] if s.get("name") == "Verify the row automation editor ran")
        self.assertEqual(feature["env"]["REQUIRE_WEBHOOK_POLICY"], "${{ inputs.require_workspace_webhook_policy }}")
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / "env"
            log = Path(directory) / "output"
            subprocess.run(["bash", "-e", "-c", feature["run"]], check=True,
                           env={**os.environ, **options, "GITHUB_ENV": str(env_file)})
            self.assertIn("APPFLOWY_TEST_REQUIRE_WORKSPACE_WEBHOOK_POLICY=true", env_file.read_text().splitlines())
            command = check["run"].replace("/tmp/test_output.txt", str(log))
            for marker, expected in [("", 1), ("false", 1), ("true", 0)]:
                log.write_text(f"Verified owner workspace webhook setting: {marker}\nVerified row automation editor: enabled\n")
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", command], capture_output=True,
                                        env={**os.environ, "APPFLOWY_TEST_REQUIRE_ROW_AUTOMATIONS": "true",
                                             "APPFLOWY_TEST_REQUIRE_WORKSPACE_WEBHOOK_POLICY": "true"})
                self.assertEqual(result.returncode, expected, marker)

    def test_automation_editor_needs_a_completed_ui_case_and_checks_nested_failures(self):
        step = next(s for s in self.cloud["steps"] if s.get("name") == "Verify the row automation editor ran")
        self.assertEqual(step["if"], "matrix.cloud_test_suite == 'database_automations'")
        verified = "Verified row automation editor: "
        nested = "EXCEPTION CAUGHT BY FLUTTER TEST FRAMEWORK"
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "output"
            script = step["run"].replace("/tmp/test_output.txt", str(log))
            for strict, output, expected in [
                (True, verified + "enabled", 0),
                (True, verified + "disabled", 1),
                (False, verified + "disabled", 0),
                (False, verified + "enabled", 0),
                (False, "00:00 +1: All tests passed!", 1),
                (True, nested + "\n" + verified + "enabled\nAll tests passed!", 1),
                (False, verified + "disabled\nTest failed. See exception logs above.", 1),
            ]:
                with self.subTest(strict=strict, output=output):
                    log.write_text(output + "\n")
                    result = subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                                            env={**os.environ, "APPFLOWY_TEST_REQUIRE_ROW_AUTOMATIONS": str(strict).lower()},
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_invalid_manifest_fails_instead_of_omitting_tests(self):
        for manifest in [
            [], {}, "workspace", [1], ["workspace", "workspace"], ["bad;name"],
        ]:
            with self.subTest(manifest=manifest):
                result, output = self.select_suites(manifest)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(output, "")

    def test_matrix_consumes_preparation_output(self):
        self.assertEqual(
            self.prepare["outputs"]["cloud_test_suites"],
            "${{ steps.cloud-test-suites.outputs.suites }}",
        )
        self.assertEqual(
            self.cloud["strategy"]["matrix"]["cloud_test_suite"],
            "${{ fromJSON(needs.prepare-linux.outputs.cloud_test_suites) }}",
        )
        self.assertIn("prepare-linux", self.cloud["needs"])
        self.assertFalse(self.cloud["strategy"]["fail-fast"])

    def test_logging_keeps_flutter_exit_status(self):
        for code, output in [
            (0, "✅ example"),
            (1, "❌ example (failed)"),
            (17, "Compiler failed before registering tests"),
        ]:
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as directory:
                script = self.execution_script(directory)
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", script],
                    env={**os.environ, "STUB_EXIT": str(code), "STUB_OUTPUT": output},
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(output, result.stdout)
                self.assertEqual(result.stdout.count(output), 1)
                self.assertEqual(
                    (Path(directory) / "test_output.txt").read_text(), output + "\n",
                )

    def test_prerequisites_keep_full_logs_and_stop_at_the_first_failure(self):
        step = next(step for step in self.cloud["steps"]
                    if step.get("name") == "Install prerequisites")
        stub = '''sudo() {
          echo "setup-command: $*"
          if [[ "$*" == *" --fetch update" ]]; then
            for ((i=0; i<150; i++)); do echo "package progress $i"; done
            echo "package repository result"
            return "$STUB_EXIT"
          fi
        }
        '''
        for code in (0, 17):
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as directory:
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", stub + step["run"]],
                    env={**os.environ, "RUNNER_TEMP": directory, "STUB_EXIT": str(code)},
                    capture_output=True, text=True, timeout=5,
                )
                log = (Path(directory) / "flutter-prerequisites.log").read_text()
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn("package progress 0\n", log)
                self.assertIn("package progress 149\n", log)
                if code:
                    self.assertIn("package repository result", result.stdout)
                    self.assertNotIn("package progress 0\n", result.stdout)
                    self.assertNotIn("libgstreamer", log)
                    self.assertNotIn("prerequisites installed", result.stdout)
                else:
                    self.assertIn("libgstreamer", log)
                    self.assertIn("network-manager postgresql-client", log)
                    self.assertNotIn("package progress", result.stdout)

    def test_real_failure_is_not_masked_by_cleanup_exception(self):
        output = (
            "🎉 1 tests passed.\n"
            "unhandled error during finalization of test\n"
            "PathNotFoundException: Deletion failed flutter_test_listener\n"
            "❌ example (failed)"
        )
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [
                    "bash", "-e", "-o", "pipefail", "-c",
                    self.execution_script(directory),
                ],
                env={**os.environ, "STUB_EXIT": "1", "STUB_OUTPUT": output},
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 1, result.stderr)

    def test_runner_receives_the_https_cloud_endpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            arguments = Path(directory) / "flutter-arguments"
            script = (
                'flutter() { printf "%s\\n" "$@" > "$FLUTTER_ARGUMENTS"; }\n'
                + self.execution_script(directory, include_stub=False)
            )
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                env={
                    **os.environ,
                    **self.cloud["env"],
                    "FLUTTER_ARGUMENTS": str(arguments),
                },
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                "--dart-define=APPFLOWY_CLOUD_URL=https://localhost",
                arguments.read_text().splitlines(),
            )

    def test_timeline_suite_uses_prebuilt_image_and_verifies_self_hosted_cloud(self):
        environment = yaml.safe_load(WORKFLOW.read_text())["env"]
        self.assertEqual(environment["CLOUD_VERSION"], "latest-amd64")
        self.assertEqual(environment["TIMELINE_CLOUD_IMAGE"],
                         "${{ inputs.timeline_cloud_image || vars.DESKTOP_TIMELINE_CLOUD_IMAGE || "
                         "'appflowyinc/appflowy_cloud:latest-amd64' }}")
        registry = next(step for step in self.cloud["steps"]
                        if "published registry" in step.get("name", ""))
        self.assertEqual(registry["env"]["TIMELINE"], "${{ matrix.cloud_test_suite == 'timeline' }}")
        self.assertEqual(registry["env"]["TIMELINE_IMAGE"],
                         "${{ env.TIMELINE_CLOUD_IMAGE }}")
        self.assertIn("desktop_cloud_runtime.py registry", registry["run"])
        for step in self.cloud["steps"]:
            self.assertNotIn("APPFLOWY_CLOUD_BUILD_FEATURES", step.get("run", ""))
            self.assertNotIn("build appflowy_cloud", step.get("run", ""))

        verification = next(
            step for step in self.cloud["steps"]
            if step.get("name") == "Verify self-hosted Cloud for Timeline tests"
        )
        self.assertEqual(verification["if"], "matrix.cloud_test_suite == 'timeline'")
        self.assertIn("/api/server-info", verification["run"])
        self.assertIn("self_hosted", verification["run"])

    def test_output_is_visible_before_flutter_finishes(self):
        with tempfile.TemporaryDirectory() as directory:
            stub = 'flutter() { echo "test has started"; read -r release; }\n'
            script = stub + self.execution_script(directory, include_stub=False)
            process = subprocess.Popen(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                readable, _, _ = select.select([process.stdout], [], [], 3)
                self.assertTrue(
                    readable, "Test progress stayed buffered until command completion",
                )
                self.assertEqual(process.stdout.readline().strip(), "test has started")
                self.assertIsNone(process.poll())
            finally:
                process.communicate(input="finish\n", timeout=5)
            self.assertEqual(process.returncode, 0)

    def test_timeout_leaves_budget_for_partial_log_uploads(self):
        self.assertEqual(self.cloud["timeout-minutes"], 60)
        self.assertEqual(self.test_step["timeout-minutes"], 45)
        steps = self.cloud["steps"]
        upload = next(
            step for step in steps
            if step.get("name") == "Upload cloud test output"
        )
        self.assertEqual(upload["if"], "always()")
        self.assertIn("/tmp/test_output.txt", upload["with"]["path"])
        self.assertIn("/tmp/cloud-test-events.jsonl", upload["with"]["path"])
        self.assertIn("${{ runner.temp }}/flutter-prerequisites.log", upload["with"]["path"])
        self.assertIn(
            "--file-reporter=json:/tmp/cloud-test-events.jsonl", self.test_step["run"],
        )
        self.assertLess(steps.index(self.test_step), steps.index(upload))
        for name in ["Collect Docker logs", "Upload Docker logs"]:
            step = next(step for step in steps if step.get("name") == name)
            self.assertEqual(step["if"], "failure() || cancelled()")

    def execution_script(self, directory, include_stub=True):
        # Exercise only test execution/reporting, not service setup or pub get.
        script = "set +e\n" + self.test_step["run"].split("set +e\n", 1)[1]
        script = script.replace("${{ matrix.cloud_test_suite }}", "workspace")
        script = script.replace("/tmp/test_output.txt", f"{directory}/test_output.txt")
        script = script.replace("/tmp/cloud-test-events.jsonl", f"{directory}/events.jsonl")
        if include_stub:
            stub = 'flutter() { printf "%s\\n" "$STUB_OUTPUT"; return "$STUB_EXIT"; }\n'
            script = stub + script
        return script


if __name__ == "__main__":
    unittest.main()

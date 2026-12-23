"""Exercise runner selection and isolation in the shared Desktop Rust workflow."""

import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

import yaml

from test_pr_cleanup_workflows import DESKTOP_REPO, evaluate_expression, render_expression


WORKFLOW = Path(__file__).resolve().parents[1] / "workflows/rust_ci.yaml"
SELF_HOSTED = "desktop-rust-linux-x64"
HOSTED = "ubuntu-latest"
SHA = "a" * 40


class DesktopRustRunnerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        cls.inputs = workflow[True]["workflow_call"]["inputs"]
        cls.jobs = workflow["jobs"]

    def test_runner_selection_requires_opt_in_and_trusted_caller_revision(self):
        option = self.inputs["self_hosted"]
        self.assertEqual(option["type"], "boolean")
        self.assertFalse(option.get("required", False))
        self.assertIs(option["default"], False)
        push = dict(event_name="push", ref="refs/heads/main", ref_type="branch", ref_protected=True)
        manual = dict(event_name="workflow_dispatch", ref="refs/heads/feature", ref_type="branch")
        cases = [
            (push, {}, SELF_HOSTED),
            (manual, {}, SELF_HOSTED),
            (dict(manual, repository="other/repo"), {}, None),
            (dict(push, event={"repository": {"private": False}}), {}, None),
            (dict(push, ref_protected=False), {}, HOSTED),
            (dict(push, ref="refs/heads/feature"), {}, HOSTED),
            (dict(manual, ref_type="tag", ref="refs/tags/v1"), {}, HOSTED),
            (dict(push, event_name="pull_request"), {}, HOSTED),
            (dict(push, event_name="pull_request_target"), {}, HOSTED),
        ]
        for event in (push, manual):
            cases.extend([
                (event, {"self_hosted": option["default"]}, HOSTED),
                (event, {"pr_ref": "b" * 40}, HOSTED),
                (event, {"cloud_source_sha": SHA}, HOSTED),
                (event, {"cloud_image_run_id": "42"}, HOSTED),
                (event, {"cloud_source_sha": SHA, "cloud_image_run_id": "42"}, HOSTED),
                (dict(event, run_attempt="2"), {}, HOSTED),
            ])
        for event, overrides, expected in cases:
            context = {
                "github": {"repository": DESKTOP_REPO, "event": {"repository": {"private": True}},
                           "run_attempt": "1", "sha": SHA, **event},
                "inputs": {"self_hosted": True, "pr_ref": SHA, **overrides},
            }
            for name, job in self.jobs.items():
                with self.subTest(job=name, event=event, inputs=overrides):
                    enabled = evaluate_expression(job["if"], context)
                    self.assertEqual(render_expression(job["runs-on"], context) if enabled else None, expected)

    def test_host_setup_and_cleanup_wrap_the_original_jobs(self):
        self.assertEqual(set(self.jobs), {"lint", "test"})
        self.assertEqual(self.jobs["test"]["env"]["TZ"], "America/Los_Angeles")
        matrix = self.jobs["test"]["strategy"]["matrix"]["include"]
        self.assertCountEqual([row["test_group"] for row in matrix],
                              ["integration_group1", "integration_group2", "other_crates"])
        for name, job in self.jobs.items():
            steps = job["steps"]
            common = "\n".join(step.get("run", "") for step in steps if "if" not in step)
            checks = ("cargo fmt", "cargo clippy") if name == "lint" else (
                "cargo test", "--exclude event-integration-test", "${{ matrix.test_group }}",
            )
            for check in ("cargo check", *checks):
                self.assertIn(check, common)
            setup, = [step for step in steps if step.get("id") == "host"]
            cleanup, = [step for step in steps if "desktop_rust_host.sh cleanup" in step.get("run", "")]
            select = next(step for step in steps if "select_desktop_toolchain.py" in step.get("run", ""))
            fetch = next(step for step in steps if "CARGO_GIT_TOKEN" in step.get("env", {}))
            self.assertLess(steps.index(select), steps.index(setup))
            self.assertLess(steps.index(setup), steps.index(fetch))
            self.assertIs(steps[-1], cleanup)
            self.assertIn("always()", cleanup["if"])
            rows = matrix if name == "test" else [{"test_group": "lint"}]
            for row in rows:
                with self.subTest(group=row["test_group"]):
                    command = render_expression(setup["run"], {"matrix": row})
                    self.assertEqual(shlex.split(command)[-2:], ["setup", row["test_group"]])
                    self.assertIn("desktop_rust_host.sh", command)
                    for environment, active in (("self-hosted", True), ("github-hosted", False)):
                        context = {"runner": {"environment": environment}, "matrix": row}
                        self.assertEqual(evaluate_expression(setup["if"], context), active)
                        for outcome in ("success", "failure", "cancelled", "skipped"):
                            context["steps"] = {"host": {"outcome": outcome}}
                            self.assertEqual(evaluate_expression(cleanup["if"], context),
                                             active and outcome != "skipped")

    def test_tests_are_built_before_they_wait_for_the_packaging(self):
        steps = {step.get("name"): step for step in self.jobs["test"]["steps"]}
        order = ["Build the tests", "Wait until YOGA has packed the Flutter project",
                 "Run the complete PDF export regression targets", "Run Tests"]
        self.assertEqual([name for name in steps if name in order], order)
        for environment in ("self-hosted", "github-hosted"):
            self.assertEqual(evaluate_expression(steps[order[1]]["if"], {"runner": {"environment": environment}}),
                             environment == "self-hosted")

        def cargo_options(name, group):
            script = render_expression(steps[name]["run"], {"matrix": {"test_group": group}})
            cargo = 'cargo() { options="$*"; echo "${options%% -- *}" >> "$RUNNER_TEMP/calls"; }\n'
            with tempfile.TemporaryDirectory() as temp:
                subprocess.run(["bash", "-c", cargo + script], env={**os.environ, "RUNNER_TEMP": temp}, capture_output=True)
                return Path(temp, "calls").read_text().splitlines()

        for group in ("other_crates", "integration_group1", "integration_group2"):
            with self.subTest(group=group):
                build, = cargo_options(order[0], group)
                self.assertIn(" --no-run ", build)
                # With other options, the last step would first have to build other files.
                self.assertIn(build.replace(" --no-run", ""), cargo_options(order[3], group))

    def run_tests_step(self, group, listed, failing=None):
        """Run the real step with a cargo that lists these tests. Return the names that each process is asked to run."""
        step, = [step for step in self.jobs["test"]["steps"] if step.get("name") == "Run Tests"]
        with tempfile.TemporaryDirectory() as temp:
            cargo = Path(temp, "cargo")
            cargo.write_text(f"""#!{sys.executable}
import os, sys
if "--list" in sys.argv:
    print({listed!r})
elif "--exact" in sys.argv:
    options = sys.argv[sys.argv.index("--") + 1:]
    assert options[:2] == ["--exact", "--test-threads=2"]
    names = options[2:]
    with open(f"{temp}/asked-{{os.getpid()}}", "w") as asked:
        asked.write("\\n".join(names))
    for name in names:
        print(f"test {{name}} ... " + ("FAILED" if name == {failing!r} else "ok"))
    if {failing!r} in names:
        sys.exit("thread '{failing}' panicked at src/lib.rs")
""")
            cargo.chmod(0o700)
            result = subprocess.run(
                ["bash", "-e", "-c", render_expression(step["run"], {"matrix": {"test_group": group}})],
                env={"PATH": f"{temp}:{os.environ['PATH']}", "RUNNER_TEMP": temp}, capture_output=True, text=True)
            return result, [asked.read_text().splitlines() for asked in Path(temp).glob("asked-*")]

    def test_every_integration_test_runs_once(self):
        first = ["folder::local_test::duplicate_document_embedded_database_test", "user::af_cloud_test::chat_search"]
        second = ["database::af_cloud::user_folder_test", "document::edit_test", "local_grid_retains_labels",
                  "src/lib.rs - example (line 3)", "database_sync_transport::folder::retry"]
        listed = "\n".join([*(f"{name}: test" for name in [*second, "chat::local_ai_test::answer", *first]),
                            "folder::speed: benchmark", "", "8 tests, 1 benchmark"])
        for group, expected in (("integration_group1", first), ("integration_group2", second)):
            with self.subTest(group=group):
                result, processes = self.run_tests_step(group, listed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(processes), min(4, len(expected)))
                self.assertCountEqual([name for names in processes for name in names], expected)
                self.assertIn(f"Running {len(expected)} integration tests", result.stdout)
                for name in expected:
                    self.assertEqual(result.stdout.splitlines().count(f"test {name} ... ok"), 1)
                result, processes = self.run_tests_step(group, "0 tests, 0 benchmarks")
                self.assertEqual((result.returncode, processes), (1, []))
                self.assertIn("Found no integration tests", result.stdout)

    def test_a_failed_integration_test_fails_the_job_and_is_named(self):
        names = [f"document::test_{number}" for number in range(9)]
        listed = "\n".join(f"{name}: test" for name in names)
        for failing in (names[0], names[7]):
            with self.subTest(failing=failing):
                result, processes = self.run_tests_step("integration_group2", listed, failing)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertCountEqual([name for part in processes for name in part], names)
                self.assertEqual(result.stdout.count("panicked at"), 1)
                self.assertEqual([line for line in result.stdout.splitlines() if line.startswith("::error")],
                                 [f"::error title=Failed test::{failing}"])

    def test_document_fixture_dependencies_are_fetched_before_tests_without_passing_credentials(self):
        steps = self.jobs["test"]["steps"]
        fixture = "frontend/rust-lib/integration-test/tools/legacy_row_fixture"
        fetch, = [step for step in steps if step.get("working-directory") == fixture]
        self.assertEqual(fetch["if"], f"matrix.test_group == 'integration_group2' && hashFiles('{fixture}/Cargo.toml') != ''")
        self.assertEqual(fetch["env"], {"CARGO_GIT_TOKEN": "${{ secrets.CLIENT_READ_TOKEN }}"})
        self.assertTrue(fetch["run"].strip().endswith('with_private_cargo_auth.py" cargo fetch --locked'))
        run = next(step for step in steps if step.get("name") == "Run Tests")
        self.assertLess(steps.index(fetch), steps.index(run))
        self.assertNotIn("CARGO_GIT_TOKEN", run["env"])

    def test_disposable_runner_steps_are_never_used_on_persistent_hosts(self):
        hosted_actions = {
            "actions/setup-python", "dtolnay/rust-toolchain", "dart-lang/setup-dart",
            "szenius/set-timezone", "Swatinem/rust-cache", "mozilla-actions/sccache-action",
        }
        unsafe = ("sudo ", "apt-get ", " prune ", "docker rm ", "docker volume rm ", "docker ps ",
                  "dart pub global activate", "sccache --stop-server")
        outputs = {"sccache": {"outcome": "success"}, "exact_cloud": {"outputs": {"enabled": "false"}}}
        for name, job in self.jobs.items():
            for step in job["steps"]:
                action = step.get("uses", "").partition("@")[0]
                script = step.get("run", "")
                if action in hosted_actions or any(token in script for token in unsafe):
                    with self.subTest(job=name, step=step.get("name", action)):
                        guard = step.get("if", "true").replace("steps.exact-cloud", "steps.exact_cloud")
                        for environment in ("self-hosted", "github-hosted"):
                            context = {"steps": outputs, "runner": {"environment": environment}}
                            self.assertEqual(evaluate_expression(guard, context), environment == "github-hosted")


if __name__ == "__main__":
    unittest.main()

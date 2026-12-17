"""Exercise member preparation without compiling the Cloud workspace or contacting services."""

import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml


REPO = Path(__file__).resolve().parents[2]
HELPER = REPO / ".github/scripts/cloud_member_tests.sh"
SHARD_RUNNER = REPO / ".github/scripts/cloud_member_shard_runner.sh"
WORKFLOW = REPO / ".github/workflows/cloud_integration_ci.yaml"
LINUX_RUNNER = "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER"
OUTBOUND = "libs/appflowy-cloud-integrations/src/biz/automation_delivery.rs"
PG_CASES = ("a_pool_free_recorder_records_what_the_service_records",
            "dispatcher::checkout_measurement::measure_dispatch_checkout_and_connection_hold")
PACKAGES = [
    "workspace-folder", "collab-storage", "database-blob", "collab-access",
    "collab-indexing", "collab-snapshot", "collab-history", "collab-realtime",
    "collab-realtime-server", "indexer", "collab-stream", "database", "server-infra",
    "workspace-permission", "pdf-exporter", "collab", "collab-rt-entity", "appflowy-proto",
    "appflowy-notification", "appflowy-cloud-core",
    "appflowy-cloud-forms", "appflowy-cloud-workspace-support", "appflowy-cloud-workspace",
    "appflowy-cloud-admin", "appflowy-cloud-collab", "appflowy-cloud-workspace-access",
    "appflowy-cloud-pages", "appflowy-cloud-publishing", "appflowy-cloud-database-api",
    "appflowy-cloud-directory", "appflowy-cloud-history", "appflowy-mcp", "appflowy-mcp-core",
]
GROUP_POLICY = "biz::directory::group::tests::scim_group_members_can_exceed_the_manual_group_limit"


EXPIRED_GROUP = "dispatcher::tests::measure_expired_property_group_dispatch_transaction"


class CloudMemberPreparationTest(unittest.TestCase):
    def invoke(self, mode, *, contracts=True, ignored=False, compile_exit=0, test_exit=0,
               inventory_exit=0, extra_args=(), automation_results=None, expired_group=False,
               compiled_group=True, ignored_group=True, dispatcher_count=12, other_ignored=False,
               shard=None, outbound=False, prebuilt=False, host="x86_64-unknown-linux-gnu"):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            if outbound:
                path = root / OUTBOUND
                path.parent.mkdir(parents=True)
                path.touch()
            if automation_results is not None:
                path = root / "libs/automation-engine/src/dispatcher/checkout_measurement.rs"
                path.parent.mkdir(parents=True)
                path.touch()
                (root / "libs/automation-engine/Cargo.toml").touch()
                (root / "postgres-results").write_text(automation_results)
            if expired_group:
                path = root / "libs/automation-engine/src/dispatcher/tests.rs"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("async fn measure_expired_property_group_dispatch_transaction() {}")
                (root / "libs/automation-engine/Cargo.toml").touch()
            if contracts:
                for relative in ["libs/appflowy-cloud-directory/src/api/scim/user_attributes.rs",
                                 "libs/appflowy-mcp-core/src/workspace_token.rs"]:
                    path = root / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
            inventory = [f"api::scim::tests::case_{index}: test" for index in range(51)]
            inventory += [f"biz::directory::status::tests::case_{index}: test"
                          for index in range(11)]
            inventory += [f"workspace_token::tests::case_{index}: test" for index in range(3)]
            inventory.append(f"{GROUP_POLICY}: test")
            ignored_cases = [inventory[0]] if ignored else []
            if expired_group:
                for prefix, count in [("automation::run_queue_tests::conformance::", 12),
                                      ("dispatcher::tests::", dispatcher_count), ("executor::race_tests::", 10)]:
                    inventory.extend(f"{prefix}case_{n}: test" for n in range(count))
                if compiled_group:
                    inventory.append(f"{EXPIRED_GROUP}: test")
                if ignored_group:
                    ignored_cases.append(f"{EXPIRED_GROUP}: test")
                if other_ignored:
                    ignored_cases.append("dispatcher::tests::case_0: test")
            (root / "all").write_text("\n".join(inventory) + "\n")
            (root / "ignored").write_text("".join(line + "\n" for line in ignored_cases))
            binary = root / "bin"
            binary.mkdir()
            cargo = binary / "cargo"
            cargo.write_text(f"#!{sys.executable}\n" + '''import json, os, pathlib, sys
args = sys.argv[1:]
with open("calls.jsonl", "a") as output:
    output.write(json.dumps({"args": args, "RUST_LOG": os.getenv("RUST_LOG"),
                            "DISABLE_CI_TEST_LOG": os.getenv("DISABLE_CI_TEST_LOG"),
                            "runners": {name: value for name, value in os.environ.items()
                                        if name.startswith("CARGO_TARGET_")
                                        and name.endswith("_RUNNER")}}) + "\\n")
if "--ignored" in args and "--exact" in args:
    assert os.environ["NOTIFICATION_TEST_DATABASE_URL"] == os.environ["DATABASE_URL"]
    print(pathlib.Path("postgres-results").read_text(), end="")
    sys.exit(0)
if "--list" in args:
    print(pathlib.Path("ignored" if "--ignored" in args else "all").read_text(), end="")
    sys.exit(int(os.environ["INVENTORY_EXIT"]))
if "--no-run" in args:
    sys.exit(int(os.environ["COMPILE_EXIT"]))
if "--include-ignored" in args:
    sys.exit(0)
sys.exit(int(os.environ["TEST_EXIT"]))
''')
            cargo.chmod(0o755)
            rustc = binary / "rustc"
            rustc.write_text("#!/bin/sh\n"
                             'echo "$*" >> rustc-calls\n'
                             f'printf "rustc 1.98.1\\nbinary: rustc\\nhost: {host}\\n"\n')
            rustc.chmod(0o755)
            # Hermetic: no runner, shard or compiler choice leaks in from the caller.
            inherited = {name: value for name, value in os.environ.items()
                         if name not in {"CLOUD_MEMBER_SHARD", "RUSTC"}
                         and not (name.startswith("CARGO_TARGET_") and name.endswith("_RUNNER"))}
            helper = HELPER
            if prebuilt:
                helper = binary / HELPER.name
                shutil.copy2(HELPER, helper)
                shutil.copy2(SHARD_RUNNER, binary / SHARD_RUNNER.name)
                (binary / "cloud_member_binaries.py").write_text(cargo.read_text())
            result = subprocess.run(
                ["bash", str(helper), mode, *extra_args], cwd=root,
                env={**inherited, "PATH": f"{binary}:{os.environ['PATH']}",
                     "RUST_LOG": "inherited", "DISABLE_CI_TEST_LOG": "false",
                     "DATABASE_URL": "postgres://member-fixture/postgres",
                     "APPFLOWY_TEST_REDIS_URL": "redis://127.0.0.1:6390",
                     "INVENTORY_EXIT": str(inventory_exit), "COMPILE_EXIT": str(compile_exit),
                     "TEST_EXIT": str(test_exit), "CLOUD_MEMBER_PREBUILT": str(prebuilt).lower(),
                     **({} if shard is None else {"CLOUD_MEMBER_SHARD": shard})},
                text=True, capture_output=True, timeout=10, check=False,
            )
            calls = root / "calls.jsonl"
            self.rustc_calls = ((root / "rustc-calls").read_text().splitlines()
                                if (root / "rustc-calls").exists() else [])
            return result, ([json.loads(line) for line in calls.read_text().splitlines()]
                            if calls.exists() else [])

    def test_preparation_lists_guards_and_compiles_the_complete_unchanged_graph(self):
        result, calls = self.invoke("prepare")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        package_args = [part for package in PACKAGES for part in ("-p", package)]
        self.assertEqual([call["args"] for call in calls], [
            ["test", "--locked", *package_args, "--lib", "--", "--list"],
            ["test", "--locked", *package_args, "--lib", "--", "--ignored", "--list"],
            ["test", "--locked", *package_args, "--no-run"],
        ])
        self.assertEqual(calls[-1]["RUST_LOG"], "info")
        self.assertEqual(calls[-1]["DISABLE_CI_TEST_LOG"], "true")
        self.assertIn("51 selected, 0 ignored", result.stdout)
        self.assertIn("11 selected, 0 ignored", result.stdout)
        self.assertIn("3 selected, 0 ignored", result.stdout)

    def test_old_sources_still_compile_all_targets_without_contract_guards(self):
        result, calls = self.invoke("prepare", contracts=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"][-1], "--no-run")
        self.assertNotIn("--lib", calls[0]["args"])

    def test_ignored_required_case_stops_before_the_all_target_build(self):
        result, calls = self.invoke("prepare", ignored=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("--list" in call["args"] for call in calls))

    def test_inventory_or_compile_failure_fails_preparation(self):
        for options, expected_calls, exit_code in [
            ({"inventory_exit": 41}, 1, 41), ({"compile_exit": 42}, 3, 42),
        ]:
            with self.subTest(options=options):
                result, calls = self.invoke("prepare", **options)
                self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
                self.assertEqual(len(calls), expected_calls)

    def test_run_preserves_unfiltered_targets_doctests_environment_and_failure(self):
        result, calls = self.invoke("run", test_exit=43)
        self.assertEqual(result.returncode, 43, result.stdout + result.stderr)
        package_args = [part for package in PACKAGES for part in ("-p", package)]
        self.assertEqual(calls, [{
            "args": ["test", "--locked", "--no-fail-fast", *package_args, "--", "--test-threads=1"],
            "RUST_LOG": "info", "DISABLE_CI_TEST_LOG": "true", "runners": {},
        }])
        for selector in ("--lib", "--bins", "--tests", "--doc", "--ignore", "--skip"):
            self.assertNotIn(selector, calls[0]["args"])
        # Without a shard there is no runner and no host lookup.
        self.assertEqual(self.rustc_calls, [])
        self.assertNotIn("shard", result.stdout)

    def shard_run(self, shard, **options):
        """Runs `run` as one shard of a Cloud source with the PostgreSQL measurements and the
        provider suite, both of which pass."""
        passed = "".join(f"test {name} ... ok\n" for name in PG_CASES)
        return self.invoke("run", shard=shard, automation_results=passed, outbound=True,
                           **options)

    def test_every_shard_runs_the_complete_selection_through_the_shard_runner(self):
        _, unsharded = self.shard_run(None)
        member = unsharded[0]
        self.assertEqual(member["runners"], {})
        for index in range(1, 5):
            with self.subTest(shard=index):
                result, calls = self.shard_run(f"{index}/4")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                # The same package selection, arguments and log settings as without shards: only
                # the runner differs, so Cargo resolves the same features in every shard.
                self.assertEqual({**calls[0], "runners": {}}, member)
                self.assertEqual(calls[0]["runners"], {LINUX_RUNNER: str(SHARD_RUNNER)})
                self.assertTrue(Path(calls[0]["runners"][LINUX_RUNNER]).is_absolute())
                self.assertEqual(self.rustc_calls, ["-vV"])
                self.assertIn(f"==> Shared libraries shard {index}/4", result.stdout)

    def test_only_shard_one_runs_the_exact_suites_and_without_the_runner(self):
        _, unsharded = self.shard_run(None)
        self.assertEqual(len(unsharded), 3, "member run, PostgreSQL measurements, providers")
        result, calls = self.shard_run("1/4")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # They select tests by exact name across binaries, so the runner must not skip any.
        self.assertEqual([call["args"] for call in calls], [call["args"] for call in unsharded])
        self.assertEqual([call["runners"] for call in calls[1:]], [{}, {}])
        self.assertIn("--exact", calls[1]["args"])
        self.assertIn("appflowy-cloud-integrations", calls[2]["args"])
        for index in (2, 3, 4):
            with self.subTest(shard=index):
                result, calls = self.shard_run(f"{index}/4")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(calls), 1, calls)
                self.assertIn("--no-fail-fast", calls[0]["args"])
                self.assertIn("shard 1 runs the PostgreSQL measurements", result.stdout)

    def test_a_shard_keeps_the_member_run_failure(self):
        for index, expected_calls in [(1, 3), (2, 1), (4, 1)]:
            with self.subTest(shard=index):
                result, calls = self.shard_run(f"{index}/4", test_exit=43)
                self.assertEqual(result.returncode, 43, result.stdout + result.stderr)
                self.assertEqual(len(calls), expected_calls)

    def test_the_runner_variable_names_the_host_target(self):
        result, calls = self.shard_run("3/4", host="aarch64-apple-darwin")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls[0]["runners"],
                         {"CARGO_TARGET_AARCH64_APPLE_DARWIN_RUNNER": str(SHARD_RUNNER)})
        result, calls = self.shard_run("3/4", host="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot read the Rust host target", result.stderr)
        self.assertEqual(calls, [])

    def test_prebuilt_shards_share_binaries_and_run_real_doctests_once(self):
        for i in range(1, 5):
            with self.subTest(shard=i):
                result, calls = self.invoke("run", prebuilt=True, shard=f"{i}/4")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls[0]["args"], ["run", *PACKAGES, "--"])
                if i == 1:
                    self.assertEqual(calls[1]["args"],
                                     ["test", "--locked", "--doc", "--no-fail-fast",
                                      *[arg for p in PACKAGES for arg in ("-p", p)],
                                      "--", "--test-threads=1"])
                    self.assertEqual(calls[1]["runners"], {})
                else:
                    self.assertEqual(len(calls), 1)

    def test_an_invalid_shard_stops_before_cargo(self):
        for shard in ("0/4", "5/4", "1/0", "one/4", "1/4/4", " 1/4", "-1/4", "01/4"):
            with self.subTest(shard=shard):
                result, calls = self.shard_run(shard)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("::error::CLOUD_MEMBER_SHARD", result.stderr)
                self.assertEqual(calls, [])

    def test_preparation_is_the_same_in_every_shard(self):
        _, unsharded = self.invoke("prepare", outbound=False)
        for shard in ("1/4", "4/4", "invalid"):
            with self.subTest(shard=shard):
                result, calls = self.invoke("prepare", shard=shard)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, unsharded)
                self.assertEqual(self.rustc_calls, [])

    def test_a_failed_member_binary_still_runs_the_postgres_measurements(self):
        passed = "".join(f"test {name} ... ok\n" for name in (
            "a_pool_free_recorder_records_what_the_service_records",
            "dispatcher::checkout_measurement::measure_dispatch_checkout_and_connection_hold"))
        result, calls = self.invoke("run", test_exit=43, automation_results=passed)
        self.assertEqual(result.returncode, 43, result.stdout + result.stderr)
        self.assertEqual(len(calls), 2, "the measurements ran after the failed member run")
        self.assertIn("--no-fail-fast", calls[0]["args"])
        self.assertIn("--ignored", calls[1]["args"])

    def test_automation_requires_both_disposable_postgres_cases_to_execute(self):
        recorder = "a_pool_free_recorder_records_what_the_service_records"
        dispatch = "dispatcher::checkout_measurement::measure_dispatch_checkout_and_connection_hold"
        passed = [f"test {case} ... ok" for case in (recorder, dispatch)]
        for lines, success in [(passed, True), (passed[:1], False),
                               ([f"test {recorder} ... ignored", passed[1]], False),
                               ([passed[0], f"test {dispatch}_other ... ok"], False)]:
            with self.subTest(lines=lines):
                result, calls = self.invoke("run", automation_results="\n".join(lines) + "\n")
                self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
                self.assertEqual(len(calls), 2)
                args = calls[1]["args"]
                member = [arg for arg in calls[0]["args"][:-2] if arg != "--no-fail-fast"]
                self.assertEqual(args[:args.index("--lib")], member)
                self.assertEqual(args[args.index("--lib"):],
                                 ["--lib", "--test", "delivery", "--", "--exact", "--ignored",
                                  recorder, dispatch, "--test-threads=1", "--show-output"])

    def test_automation_sources_run_the_shared_entity_tests_for_workspace_settings(self):
        for mode in ("prepare", "run"):
            with self.subTest(mode=mode):
                result, legacy = self.invoke(mode, contracts=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("appflowy-entity", legacy[0]["args"])
                result, calls = self.invoke(mode, expired_group=True, automation_results="\n".join(
                    f"test {name} ... ok" for name in (
                        "a_pool_free_recorder_records_what_the_service_records",
                        "dispatcher::checkout_measurement::measure_dispatch_checkout_and_connection_hold",
                        EXPIRED_GROUP,
                    )))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                packages = calls[0]["args"]
                self.assertIn(("-p", "appflowy-entity"), list(zip(packages, packages[1:])))

    def test_dispatch_guard_requires_regular_cases_and_the_separate_measurement(self):
        for options, success in [({}, True), ({"compiled_group": False}, False),
                                 ({"ignored_group": False}, False), ({"dispatcher_count": 11}, False),
                                 ({"other_ignored": True}, False)]:
            with self.subTest(options=options):
                result, calls = self.invoke("prepare", expired_group=True, **options)
                self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
                self.assertEqual(len(calls), 3 if success else 2)

    def test_group_measurement_must_have_its_own_passing_result(self):
        other_cases = ("a_pool_free_recorder_records_what_the_service_records",
                       "dispatcher::checkout_measurement::measure_dispatch_checkout_and_connection_hold")
        passed = "".join(f"test {name} ... ok\n" for name in other_cases)
        for tail, success in [(f"test {EXPIRED_GROUP} ... ok\n", True), ("", False),
                              (f"test {EXPIRED_GROUP} ... ignored\n", False),
                              (f"test {EXPIRED_GROUP}_other ... ok\n", False)]:
            with self.subTest(tail=tail):
                result, calls = self.invoke("run", expired_group=True, automation_results=passed + tail)
                self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
                args = calls[-1]["args"]
                self.assertEqual(args[args.index("--ignored") + 1:args.index("--test-threads=1")],
                                 [*other_cases, EXPIRED_GROUP])

    def test_invalid_mode_cannot_invoke_cargo(self):
        result, calls = self.invoke("invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_member_preparation_receives_tools_when_root_and_ollama_are_disabled(self):
        job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test"]
        steps = job["steps"]
        checkout = next(step for step in steps if step.get("name") == "Checkout CI tools")
        prepare = next(step for step in steps
                       if step.get("name") == "Prepare shared library test binaries")
        members = [lane for lane in job["strategy"]["matrix"]["include"]
                   if lane["test_service"] == "appflowy_cloud_member_packages"]
        self.assertTrue(members)
        # Match the actual member lanes: they use Cargo locally and never select Ollama.
        for member in members:
            self.assertEqual(member["cache_group"], "members")
            self.assertFalse(member.get("test_package_search", False))
            self.assertFalse(member.get("test_package_ai", False))
            self.assertFalse(member.get("test_targets"))
            self.assertFalse(member.get("ollama", False))
        # Preparation does not depend on the shard.
        self.assertNotIn("env", prepare)
        self.assertNotIn("matrix.member_shard", prepare["run"])
        env = {"CLOUD_RUN_ROOT": "false", "AI_ON_OLLAMA": "false"}

        self.assertNotIn("if", checkout)
        self.assertEqual(checkout["with"]["ref"], "${{ job.workflow_sha }}")
        self.assertEqual(checkout["with"]["path"], "ci-tools")
        self.assertLess(steps.index(checkout), steps.index(prepare))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertFalse((root / "ci-tools").exists())
            tools = root / checkout["with"]["path"] / ".github/scripts"
            tools.mkdir(parents=True)
            shutil.copy2(HELPER, tools / HELPER.name)
            cargo = root / "cargo"
            cargo.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            cargo.chmod(0o755)
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", prepare["run"]], cwd=root,
                env={**os.environ, **env, "PATH": f"{root}:{os.environ['PATH']}"},
                text=True, capture_output=True, timeout=10, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("--no-run", result.stdout)

    def test_workflow_bounds_member_preparation_and_execution_without_changing_other_lanes(self):
        job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test"]
        lanes = job["strategy"]["matrix"]["include"]
        members = [lane for lane in lanes
                   if lane["test_service"] == "appflowy_cloud_member_packages"]
        self.assertEqual(len(members), 4)
        steps = job["steps"]
        prepare = next(step for step in steps
                       if step.get("name") == "Prepare shared library test binaries")
        run = next(step for step in steps if step.get("name") == "Run Tests")
        for member in members:
            with self.subTest(topic=member["topic"]):
                self.assertEqual(member["timeout_minutes"], 115)
                self.assertEqual(member["test_timeout_minutes"], 60)
                # The job budget covers both step deadlines plus setup and cleanup.
                self.assertGreaterEqual(
                    member["timeout_minutes"],
                    prepare["timeout-minutes"] + member["test_timeout_minutes"] + 10)
        self.assertEqual([lane for lane in lanes if "test_timeout_minutes" in lane], members)
        for lane in lanes:
            if lane not in members:
                self.assertEqual(lane.get("test_timeout_minutes", 50), 50)
        self.assertEqual(prepare["if"], "matrix.test_service == 'appflowy_cloud_member_packages'")
        self.assertEqual(prepare["timeout-minutes"], 45)
        self.assertIn("bash ci-tools/.github/scripts/cloud_member_tests.sh prepare", prepare["run"])
        self.assertEqual(run["timeout-minutes"], "${{ matrix.test_timeout_minutes || 50 }}")
        self.assertIn("bash ci-tools/.github/scripts/cloud_member_tests.sh run", run["run"])
        # Each lane tells the helper which shard it runs.
        self.assertEqual(run["env"]["CLOUD_MEMBER_SHARD"], "${{ matrix.member_shard }}")
        self.assertLess(steps.index(prepare), steps.index(run))
        self.assertEqual(job["timeout-minutes"],
                         "${{ matrix.member_shard && needs.request_member_tests.result != 'skipped' && 300 || matrix.timeout_minutes || 60 }}")


if __name__ == "__main__":
    unittest.main()

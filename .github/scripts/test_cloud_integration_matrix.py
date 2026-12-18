"""Regression checks for Cloud integration topic grouping and target coverage."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest

import yaml

from test_pr_cleanup_workflows import evaluate_expression, event_context, render_expression


REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github/workflows/cloud_integration_ci.yaml"
SEARCH_INDEX = "database::database_index_test"
SEARCH_RESTORE = "database::database_history_test::search_restore"
SCIM_GROUP_POLICY = "biz::directory::group::tests::scim_group_members_can_exceed_the_manual_group_limit"
SELF_HOST_STATUS_AUDIT = "biz::directory::status::tests::retry_audits_the_admin_and_rolls_back_when_required_audit_fails"
FEED_ONE_EVENT = "detector::tests::racing_detectors_emit_one_event"
GUARD_ERROR = "::error::Required regression coverage is missing or ignored"
# The automation engine's member-lane guards (Cloud automation engine plan §12.5, H02):
# fake-inventory suite -> (test path prefix, minimum count with none ignored).
ENGINE_GUARDS = {
  "conformance": ("automation::run_queue_tests::conformance::", 12),
  "dispatcher": ("dispatcher::tests::", 12),
  "executor_races": ("executor::race_tests::", 10),
}
ENGINE_MINIMUMS = {suite: minimum for suite, (_, minimum) in ENGINE_GUARDS.items()}
# Fake-inventory suites whose test paths contain an engine guard's prefix without starting with
# it, as a nested module of the same name would.
ENGINE_DECOYS = {f"{suite}_decoy": f"lifecycle::{prefix}"
                 for suite, (prefix, _) in ENGINE_GUARDS.items()}
AUTOMATIONS_FLAG = "APPFLOWY_DATABASE_AUTOMATIONS_ENABLED"
WORKER_BUDGET = "APPFLOWY_CI_WORKER_DATABASE_MAX_CONNECTIONS"
WORKER_RATE = "APPFLOWY_CI_DATABASE_AUTOMATION_RUNS_PER_MINUTE"
ENGINE_POOL = "APPFLOWY_DATABASE_AUTOMATION_PG_CONNECTIONS"
# What docker-compose-ci.yml's ${NAME:-default} gives Worker when nothing sets these names.
CI_COMPOSE_DEFAULTS = {WORKER_BUDGET: "21", ENGINE_POOL: "4", WORKER_RATE: "10"}
# Worker's connections without the engine. With the flag on, the engine reserves its pool plus
# one control connection on top (Cloud automation engine design §7.16).
WORKER_BASE_CONNECTIONS = 16


def selected_packages(command):
  """The packages one recorded cargo call selects with `-p`."""
  return [package for flag, package in zip(command, command[1:]) if flag == "-p"]


def dotenv_entries(text):
  """The plain `KEY=value` lines CI writes to .env, in order, as (key, value). Quoting and
  inline comments are simplified."""
  entries = []
  for line in text.splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
      key, value = line.removeprefix("export ").split("=", 1)
      entries.append((key.strip(), value.strip().strip("'\"")))
  return entries


def compose_dotenv(text):
  """Resolves .env as Docker Compose does for interpolation: in order, so a key assigned twice
  takes its last value (checked against `docker compose config`)."""
  return dict(dotenv_entries(text))


def dotenv_definitions(text, name):
  """Every value .env gives `name`, in order. Compose interpolates with the last one, but
  dotenvy, which host-side tests load .env with, keeps the first, so the two agree only on a
  key that .env defines once."""
  return [value for key, value in dotenv_entries(text) if key == name]


def workflow_assignments(text, name):
  """Every value the workflow assigns to `name`: `NAME=value` in scripts and .env lines, or
  `NAME: value` in env mappings. Comment lines assign nothing and are skipped, and so is a
  pattern anchored at a line's start (`^NAME=` in sed or grep), which finds a definition
  instead of making one."""
  code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
  return re.findall(rf"(?<!\^)\b{name}['\"]?\s*[=:]\s*['\"]?([^\s'\"|]*)", code)


def step_commands(step):
  """What a workflow step does: its script without comment lines, and its action inputs."""
  script = "\n".join(line for line in step.get("run", "").splitlines()
                     if not line.lstrip().startswith("#"))
  return "\n".join([script, *(str(value) for value in (step.get("with") or {}).values())])


def render_run_tests(lane):
  workflow = yaml.safe_load(WORKFLOW.read_text())
  run = next(step["run"] for step in workflow["jobs"]["test"]["steps"]
             if step.get("name") == "Run Tests")
  replacements = {
    "${{ matrix.test_service }}": lane["test_service"],
    "${{ matrix.test_modules }}": lane.get("test_modules", ""),
    "${{ matrix.test_skips }}": lane.get("test_skips", ""),
    "${{ matrix.test_targets }}": lane.get("test_targets", ""),
    "${{ matrix.test_package_search == true }}": str(
      lane.get("test_package_search", False)
    ).lower(),
    "${{ matrix.test_root_unit == true }}": str(
      lane.get("test_root_unit", False)
    ).lower(),
  }
  for expression, value in replacements.items():
    run = run.replace(expression, value)
  return run


class CloudIntegrationMatrixTest(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    workflow = yaml.safe_load(WORKFLOW.read_text())
    cls.job = workflow["jobs"]["test"]
    cls.image_source = workflow["jobs"]["image_source"]
    cls.lanes = cls.job["strategy"]["matrix"]["include"]

  def lane(self, service):
    return next(lane for lane in self.lanes if lane["test_service"] == service)

  def test_minio_readiness_authenticates_and_preserves_optional_bucket(self):
    probe = next(step["run"] for step in self.job["steps"] if step.get("name") == "Wait for MinIO to be ready")
    mocks = """
      sleep() { :; }
      curl() { [[ "$*" == *minio/health/ready || "$PUBLIC_BUCKET" == yes ]]; }
      timeout() { shift; "$@"; }
      docker() {
        [[ "$*" == *"exec -T minio"* ]] || return 0
        echo attempt >> attempts
        bash -eu -s
      }
      mc() {
        # An authenticated empty listing succeeds. Keep command output out of the runner log.
        echo private-storage-data
        case "$*" in
          *"alias set ci http://127.0.0.1:9000 fixture private-password --api S3v4") return 0 ;;
          *"ls ci/") [[ $(wc -l < attempts) -ge "$READY_AFTER" ]] ;;
          *) return 1 ;;
        esac
      }
      export -f mc
    """
    for ready_after, public, calls, expected in (
        (1, "no", 1, "MinIO bucket listing succeeded"), (3, "no", 3, "MinIO bucket listing succeeded"),
        (11, "yes", 1, "MinIO bucket accessible via HTTP"), (11, "no", 10, "::warning::")):
      with self.subTest(ready_after=ready_after, public=public), tempfile.TemporaryDirectory() as directory:
        result = subprocess.run(
          ["bash", "-e", "-c", mocks + probe], cwd=directory, capture_output=True, text=True,
          env={**os.environ, "READY_AFTER": str(ready_after), "PUBLIC_BUCKET": public,
               "MINIO_ROOT_USER": "fixture", "MINIO_ROOT_PASSWORD": "private-password"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len((Path(directory) / "attempts").read_text().splitlines()), calls)
        self.assertIn(expected, result.stdout)
        self.assertNotIn("private-", result.stdout + result.stderr)

  def test_sql_job_budget_includes_artifact_transfer_without_relaxing_test_deadline(self):
    self.assertEqual(self.job["timeout-minutes"],
                     "${{ matrix.member_shard && needs.request_member_tests.result != 'skipped' "
                     "&& 300 || matrix.timeout_minutes || 60 }}")
    self.assertEqual(self.lane("appflowy_cloud_sql")["timeout_minutes"], 90)
    run_tests = next(step for step in self.job["steps"] if step.get("name") == "Run Tests")
    self.assertEqual(run_tests["timeout-minutes"], "${{ matrix.test_timeout_minutes || 50 }}")
    self.assertEqual(self.lane("appflowy_cloud_sql").get("test_timeout_minutes", 50), 50)

  def test_released_client_smoke_compiles_its_own_crate_and_skips_sources_without_it(self):
    smoke = self.lane("appflowy_cloud_legacy_client_smoke")
    self.assertEqual(smoke["topic"], "Released clients")
    # A cache group makes the lane install Rust, protoc and sccache. The released client's
    # dependency versions are outside the Cloud workspace graph, so it saves no Cargo snapshot.
    self.assertEqual(smoke["cache_group"], "legacy-client-smoke")
    self.assertNotIn("cache_writer", smoke)
    # No root module: the shared test step selects nothing, and the crate has its own step.
    self.assertEqual(smoke["test_modules"], "")

    names = [step.get("name") for step in self.job["steps"]]
    index = names.index("Run the released-client smoke test")
    self.assertLess(names.index("Record Cloud test source"), index)
    self.assertLess(names.index("Run Tests"), index)
    self.assertLess(index, names.index("Final seeded account deletion"))
    step = self.job["steps"][index]
    # Every Cloud branch runs this workflow; most have no such crate yet.
    self.assertEqual(
      " ".join(step["if"].split()),
      "matrix.test_service == 'appflowy_cloud_legacy_client_smoke' && "
      "hashFiles('tests/legacy_client_smoke/Cargo.toml') != ''",
    )
    # The server's snapshot timer is 60 s plus up to 60 s of jitter unless Compose forwards
    # another interval, and the test fails when no snapshot happened during its wait.
    self.assertGreater(int(step["env"]["SMOKE_SNAPSHOT_WAIT_SECS"]), 120)
    self.assertNotIn("APPFLOWY_WORKSPACE_ACTOR_SNAPSHOT_INTERVAL_SECS", step["run"])
    run = step["run"]
    # Every released desktop the Cloud source lists runs, each from its own client libraries,
    # and one failing does not skip the others.
    self.assertIn('for release in "${releases[@]}"; do', run)
    self.assertLess(run.index('./checkout_legacy.sh "$release"'), run.index("cargo test"))
    self.assertIn('cargo test || failed+=("$release")', run)
    self.assertLess(run.index("npm ci"), run.index("cargo test"))
    # The copied lockfile is the released one; Cargo adds this crate to it.
    self.assertNotIn("--locked", run)
    # The audit credits a test only from libtest's own result lines for the recorded source.
    self.assertNotIn("--quiet", run)
    # Five releases take about ten minutes each with a warm cache, and a build on top without.
    self.assertGreaterEqual(step["timeout-minutes"], 120)
    self.assertGreater(smoke["timeout_minutes"], step["timeout-minutes"])

  def test_released_client_smoke_takes_its_releases_from_the_cloud_source(self):
    names = [step.get("name") for step in self.job["steps"]]
    run = self.job["steps"][names.index("Run the released-client smoke test")]["run"]
    # The part of the step that decides which releases run, up to the loop over them.
    selection = run[run.index("releases=()"):run.index('for release in "${releases[@]}"; do')]
    listing = """#!/usr/bin/env bash
      if [ "${1:-}" = "--list" ]; then printf '%s\\n' 0.3.0 0.2.1; exit 0; fi
      exit 1
    """
    # A source from before the option takes "--list" for a release it does not know.
    without_the_option = """#!/usr/bin/env bash
      echo "no client commit recorded for desktop $1" >&2
      exit 1
    """
    # Only lines that are a version count as releases.
    noise = """#!/usr/bin/env bash
      echo "usage: checkout_legacy.sh <release>"
      echo "0.3.0 and more"
    """
    for name, script, expected in (
      ("listed", listing, "0.3.0 0.2.1"),
      ("without the option", without_the_option, "0.15.1 0.14.11"),
      ("noise", noise, "0.15.1 0.14.11"),
    ):
      with self.subTest(name), tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "checkout_legacy.sh"
        path.write_text(textwrap.dedent(script))
        path.chmod(0o755)
        printed = subprocess.run(
          ["bash", "-euo", "pipefail", "-c", selection],
          cwd=directory, check=True, capture_output=True, text=True,
        ).stdout
        self.assertEqual(printed.strip(), f"Released desktops: {expected}")

  def test_auth_is_one_serial_topic_with_both_profiles(self):
    auth = self.lane("appflowy_cloud_auth")
    self.assertEqual(auth["topic"], "Auth")
    self.assertEqual(auth["test_modules"].split(), ["scim", "ldap"])
    workflow_text = WORKFLOW.read_text()
    self.assertIn('export COMPOSE_PROFILES="${COMPOSE_PROFILES:+$COMPOSE_PROFILES,}authentik"', workflow_text)
    self.assertIn('export COMPOSE_PROFILES="${COMPOSE_PROFILES:+$COMPOSE_PROFILES,}ldap"', workflow_text)
    run = render_run_tests(auth)
    self.assertIn('"scim::"', run)
    self.assertIn('"ldap::"', run)

  def test_search_topic_runs_index_restore_and_package(self):
    search = self.lane("appflowy_cloud_search")
    self.assertEqual(search["topic"], "Search")
    self.assertEqual(search["cache_group"], "search")
    self.assertTrue(search["test_package_search"])
    self.assertIn(SEARCH_INDEX, search["test_modules"])
    self.assertIn(SEARCH_RESTORE, search["test_modules"])
    run = render_run_tests(search)
    with tempfile.TemporaryDirectory() as directory:
      calls = Path(directory) / "cargo-calls"
      fake_cargo = (
        'cargo() { printf "%s\\t" "$@" >> "$CARGO_CALLS"; '
        'printf "\\n" >> "$CARGO_CALLS"; }\n' + run
      )
      result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", fake_cargo],
        env={
          **os.environ,
          "CARGO_CALLS": str(calls),
          "CLOUD_RUN_ROOT": "false",
          "RUN_SEARCH_PACKAGE": "true",
          "TEST_SKIPS": "",
        },
        capture_output=True,
        text=True,
        check=False,
      )
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
      commands = calls.read_text().splitlines()
      self.assertTrue(any(SEARCH_INDEX in command for command in commands))
      self.assertTrue(any(SEARCH_RESTORE in command for command in commands))
      self.assertTrue(any("-p\tappflowy-search\t" in command for command in commands))

  def run_member_packages(self, *, contracts=("scim", "mcp"), counts=None,
                          ignored=(), execution_exit=0, self_host_count=12,
                          self_host_audit=True, self_host_ignored=False,
                          self_host_execution_exit=0, self_host_saml=(), self_host_saml_ignored=(),
                          service="appflowy_cloud_member_packages"):
    prefixes = {
      "scim": "api::scim::tests::",
      "status": "biz::directory::status::tests::",
      "mcp": "workspace_token::tests::",
      "feed_races": "detector::race_tests::",
      **{suite: prefix for suite, (prefix, _) in ENGINE_GUARDS.items()},
      **ENGINE_DECOYS,
    }
    exact_names = {"group": SCIM_GROUP_POLICY, "feed_one_event": FEED_ONE_EVENT}
    counts = counts if counts is not None else {"scim": 51, "group": 1, "status": 11, "mcp": 3}
    def case_name(suite, index):
      return exact_names.get(suite) or f"{prefixes[suite]}case_{index}"

    with tempfile.TemporaryDirectory() as directory:
      project = Path(directory)
      for contract, relative in {
        "scim": "libs/appflowy-cloud-directory/src/api/scim/user_attributes.rs",
        "mcp": "libs/appflowy-mcp-core/src/workspace_token.rs",
        "saml": "libs/appflowy-cloud-directory/src/biz/directory/saml_link.rs",
        "saml_scope": "libs/appflowy-cloud-directory/src/biz/directory/saml_link/tests/membership_scope.rs",
        "automation_feed": "libs/automation-feed/Cargo.toml",
        "automation_engine": "libs/automation-engine/Cargo.toml",
        "openapi": "libs/appflowy-openapi/Cargo.toml",
      }.items():
        if contract in contracts:
          source = project / relative
          source.parent.mkdir(parents=True, exist_ok=True)
          source.touch()
      (project / "all-tests").write_text("".join(
        f"{case_name(suite, index)}: test\n"
        for suite, count in counts.items() for index in range(count)
      ))
      (project / "ignored-tests").write_text("".join(
        f"{case_name(suite, 0)}: test\n" for suite in ignored
      ))
      self_host_names = [
        f"{prefixes['status']}case_{index}"
        for index in range(self_host_count - int(self_host_audit))
      ]
      if self_host_audit:
        self_host_names.append(SELF_HOST_STATUS_AUDIT)
      self_host_names.extend(self_host_saml)
      (project / "self-host-tests").write_text("".join(
        f"{name}: test\n" for name in self_host_names
      ))
      (project / "self-host-ignored-tests").write_text(
        (f"{SELF_HOST_STATUS_AUDIT}: test\n" if self_host_ignored else "") +
        "".join(f"{name}: test\n" for name in self_host_saml_ignored)
      )
      run = render_run_tests(self.lane(service))
      if service == "appflowy_cloud_member_packages":
        (project / "ci-tools").symlink_to(REPO, target_is_directory=True)
        prepare = next(step["run"] for step in self.job["steps"]
                       if step.get("name") == "Prepare shared library test binaries")
        run = prepare + "\n" + run
      fake_cargo = r'''cargo() {
        printf '%s\t' "$@" >> cargo-calls
        printf '\n' >> cargo-calls
        if [[ " $* " == *" --features self-host-af "* ]]; then
          if [[ " $* " == *" --list "* ]]; then
            if [[ " $* " == *" --ignored "* ]]; then
              cat self-host-ignored-tests
            else
              cat self-host-tests
            fi
          else
            return "$SELF_HOST_EXECUTION_EXIT"
          fi
        elif [[ " $* " == *" --no-run "* ]]; then
          return 0
        elif [[ " $* " == *" --list "* ]]; then
          if [[ " $* " == *" --ignored "* ]]; then
            cat ignored-tests
          else
            cat all-tests
          fi
        else
          return "$TEST_EXECUTION_EXIT"
        fi
      }
      export -f cargo
      ''' + run
      result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", fake_cargo],
        cwd=project,
        env={
          **os.environ,
          "CLOUD_RUN_ROOT": "false",
          "RUN_ROOT_UNIT_TESTS": "false",
          "RUN_SEARCH_PACKAGE": "false",
          "TEST_TARGETS": "",
          "TEST_SKIPS": "",
          "TEST_EXECUTION_EXIT": str(execution_exit),
          "SELF_HOST_EXECUTION_EXIT": str(self_host_execution_exit),
        },
        capture_output=True,
        text=True,
        check=False,
      )
      calls_path = project / "cargo-calls"
      calls = calls_path.read_text().splitlines() if calls_path.exists() else []
      return result, [command.rstrip("\t").split("\t") for command in calls]

  def test_managed_user_guards_and_execution_share_unfiltered_packages(self):
    result, commands = self.run_member_packages()
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    self.assertEqual(len(commands), 4)
    # A failing binary must not stop the rest, so execution alone adds --no-fail-fast.
    self.assertEqual(commands[3][2], "--no-fail-fast")
    packages = commands[3][3:-2]
    self.assertEqual(commands[3][-2:], ["--", "--test-threads=1"])
    self.assertEqual(commands[0][2:-3], packages)
    self.assertEqual(commands[1][2:-4], packages)
    self.assertEqual(commands[2][2:-1], packages)
    self.assertEqual(commands[2][-1], "--no-run")
    self.assertEqual(commands[0][-3:], ["--lib", "--", "--list"])
    self.assertEqual(commands[1][-4:], ["--lib", "--", "--ignored", "--list"])
    self.assertTrue(all(packages[i] == "-p" for i in range(0, len(packages), 2)))
    self.assertIn("appflowy-cloud-directory", packages)
    self.assertIn("appflowy-mcp-core", packages)
    self.assertIn("appflowy-mcp", packages)
    self.assertIn("api::scim::: 51 selected, 0 ignored", result.stdout)
    self.assertIn(f"{SCIM_GROUP_POLICY}: 1 selected, 0 ignored", result.stdout)
    self.assertIn("11 selected, 0 ignored", result.stdout)
    self.assertIn("3 selected, 0 ignored", result.stdout)
    self.assertFalse(any("self-host-af" in command for command in commands))

  def test_self_host_status_runs_once_in_a_separate_feature_graph(self):
    result, commands = self.run_member_packages(service="appflowy_cloud_directory_self_host")
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    self.assertEqual(len(commands), 3)
    self.assertIn("12 selected, 0 ignored", result.stdout)
    self.assertIn(f"{SELF_HOST_STATUS_AUDIT}: 1 selected, 0 ignored", result.stdout)
    self_host = ["test", "--locked", "-p", "appflowy-cloud-directory",
                 "--features", "self-host-af", "--lib", "--", "biz::directory::status::tests::"]
    self.assertEqual(commands[0], self_host + ["--list"])
    self.assertEqual(commands[1], self_host + ["--ignored", "--list"])
    self.assertEqual(commands[2], self_host + ["--test-threads=1"])

  def test_self_host_saml_filters_and_guards_follow_the_checked_out_cloud_source(self):
    saml = "biz::directory::saml_link::tests::"
    base_case = saml + "trust_configuration"
    new_cases = tuple(saml + "membership_scope::" + name for name in ("seat_wait", "mixed_memberships"))
    for contracts, cases, ignored, success in [
      (("scim", "saml"), (base_case,), (), True),
      (("scim", "saml"), (), (), False),
      (("scim", "saml", "saml_scope"), (base_case, *new_cases), (), True),
      (("scim", "saml", "saml_scope"), (base_case, new_cases[0]), (), False),
      (("scim", "saml", "saml_scope"), (base_case, *new_cases), (new_cases[0],), False),
    ]:
      with self.subTest(contracts=contracts, cases=cases, ignored=ignored):
        result, commands = self.run_member_packages(
          contracts=contracts, self_host_saml=cases, self_host_saml_ignored=ignored,
          service="appflowy_cloud_directory_self_host")
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.assertEqual(len(commands), 3 if success else 2)
        for command in commands:
          filters = command.index("--") + 1
          self.assertEqual(command[filters:filters + 2],
                           ["biz::directory::status::tests::", "saml_link::tests::"])
        if not success:
          self.assertIn("::error::Required SCIM/MCP regression coverage", result.stdout)

  def test_managed_user_guards_allow_old_sources_and_independent_features(self):
    for contracts, counts in [
      ((), {}),
      (("scim",), {"scim": 52, "group": 1, "status": 11}),
      (("mcp",), {"mcp": 4}),
    ]:
      with self.subTest(contracts=contracts):
        result, commands = self.run_member_packages(contracts=contracts, counts=counts)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(commands), 4 if contracts else 2)
        default_execution = commands[-1]
        self.assertIn("appflowy-mcp-core", default_execution)
        self.assertEqual(default_execution[-2:], ["--", "--test-threads=1"])
        self.assertFalse(any("self-host-af" in command for command in commands))
        self_host_result, self_host_commands = self.run_member_packages(
          contracts=contracts, counts=counts, service="appflowy_cloud_directory_self_host")
        self.assertEqual(self_host_result.returncode, 0, self_host_result.stdout + self_host_result.stderr)
        self.assertEqual(len(self_host_commands), 3 if "scim" in contracts else 0)

  def test_managed_user_guards_reject_missing_or_ignored_cases(self):
    for suite, minimum in {"scim": 51, "group": 1, "status": 11, "mcp": 3}.items():
      for selected, ignored in [(0, ()), (minimum - 1, ()), (minimum, (suite,))]:
        with self.subTest(suite=suite, selected=selected, ignored=ignored):
          counts = {"scim": 51, "group": 1, "status": 11, "mcp": 3, suite: selected}
          result, commands = self.run_member_packages(counts=counts, ignored=ignored)
          self.assertNotEqual(result.returncode, 0)
          self.assertIn(GUARD_ERROR, result.stdout)
          self.assertEqual(len(commands), 2, "Do not continue after a coverage guard fails")

  def test_the_automation_feed_crate_runs_with_the_members_only_where_it_exists(self):
    feed_counts = {"feed_one_event": 1, "feed_races": 7}
    for contracts, counts in [
      (("scim", "mcp", "automation_feed"),
       {"scim": 51, "group": 1, "status": 11, "mcp": 3, **feed_counts}),
      # Guarded even in a source that has neither managed-user contract.
      (("automation_feed",), feed_counts),
    ]:
      with self.subTest(contracts=contracts):
        result, commands = self.run_member_packages(contracts=contracts, counts=counts)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(commands), 4)
        self.assertTrue(all("automation-feed" in command for command in commands))
        self.assertIn(f"{FEED_ONE_EVENT}: 1 selected, 0 ignored", result.stdout)
        self.assertIn("detector::race_tests::: 7 selected, 0 ignored", result.stdout)
    # Older Cloud refs have no such package, and Cargo rejects a -p that matches none.
    result, commands = self.run_member_packages()
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    self.assertFalse(any("automation-feed" in command for command in commands))

  def test_automation_feed_guards_reject_missing_or_ignored_cases(self):
    guards = {"feed_one_event": (FEED_ONE_EVENT, 1), "feed_races": ("detector::race_tests::", 4)}
    for suite, (selector, minimum) in guards.items():
      cases = dict.fromkeys([(0, ()), (minimum - 1, ()), (minimum, (suite,))])
      for selected, ignored in cases:
        with self.subTest(suite=suite, selected=selected, ignored=ignored):
          counts = {"feed_one_event": 1, "feed_races": 4, suite: selected}
          result, commands = self.run_member_packages(
            contracts=("automation_feed",), counts=counts, ignored=ignored)
          self.assertNotEqual(result.returncode, 0)
          self.assertIn(f"{GUARD_ERROR}: {selector}", result.stdout)
          self.assertEqual(len(commands), 2, "Do not continue after a coverage guard fails")

  def test_the_automation_engine_crate_runs_with_the_members_only_where_it_exists(self):
    """T-OPS-035 (no guarantee id; H02, H51, DI-029).

    With libs/automation-engine/Cargo.toml in the Cloud source, every cargo call of the member
    lane selects -p automation-engine and the three engine guards run. Without it no call
    selects the crate, no engine guard runs and the lane passes: the conformance suite is in
    -p database, which every Cloud ref has, so an unconditional guard would fail every Cloud PR
    whose source predates the engine.

    The lane is also the only CI lane for the engine PR's tests in appflowy-notification,
    appflowy-cloud-core and appflowy-openapi: the notification gate, routing and worker, the push
    text and the OpenAPI contract (G-C1, G-C2, G-C3, G-C5, G-E26, G-A14). Every call selects the
    first two, which every Cloud ref the lane supports has, and appflowy-openapi only where
    libs/appflowy-openapi/Cargo.toml exists: release/0.19.0 predates that crate, and Cargo rejects
    a -p that matches no package.
    """
    managed = {"scim": 51, "group": 1, "status": 11, "mcp": 3}
    feed = {"feed_one_event": 1, "feed_races": 4}
    for contracts, counts in [
      (("scim", "mcp", "automation_feed", "automation_engine", "openapi"),
       {**managed, **feed, **ENGINE_MINIMUMS}),
      # The prepare step inventories a source whose only guarded contract is the engine.
      (("automation_engine", "openapi"), ENGINE_MINIMUMS),
    ]:
      with self.subTest(contracts=contracts):
        result, commands = self.run_member_packages(contracts=contracts, counts=counts)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(commands), 4, commands)
        for command in commands:
          self.assertIn("automation-engine", selected_packages(command), command)
        for prefix, minimum in ENGINE_GUARDS.values():
          self.assertIn(f"==> {prefix}: {minimum} selected, 0 ignored (minimum {minimum})",
                        result.stdout)
        self.assert_selects_the_engine_pr_crates(commands, openapi=True)
    for contracts, counts in [
      # Cloud main before the engine, which has the OpenAPI crate.
      (("scim", "mcp", "automation_feed", "openapi"), {**managed, **feed}),
      # An older Cloud ref with none of the guarded contracts and no OpenAPI crate.
      ((), {}),
    ]:
      with self.subTest(contracts=contracts):
        result, commands = self.run_member_packages(contracts=contracts, counts=counts)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(commands), 4 if contracts else 2, commands)
        for command in commands:
          self.assertNotIn("automation-engine", selected_packages(command), command)
        for prefix, _ in ENGINE_GUARDS.values():
          self.assertNotIn(f"==> {prefix}:", result.stdout)
        self.assert_selects_the_engine_pr_crates(commands, openapi="openapi" in contracts)

  def assert_selects_the_engine_pr_crates(self, commands, *, openapi):
    """Every recorded cargo call selects appflowy-notification and appflowy-cloud-core, and
    appflowy-openapi exactly when `openapi` is true."""
    self.assertTrue(commands)
    for command in commands:
      packages = selected_packages(command)
      self.assertIn("appflowy-notification", packages, command)
      self.assertIn("appflowy-cloud-core", packages, command)
      if openapi:
        self.assertIn("appflowy-openapi", packages, command)
      else:
        self.assertNotIn("appflowy-openapi", packages, command)

  def test_automation_engine_guards_reject_missing_or_ignored_cases(self):
    """T-OPS-036 (no guarantee id; H02, H51).

    Each engine guard stops the lane when its suite is missing or one test short, or has an
    ignored test, whether at the minimum or above it: before the remaining targets are built
    (`--no-run`) and before any test runs. Only the two inventory listings, which build the
    members' library test binaries, come before it. A guarded prefix must have no ignored test,
    apart from the explicitly executed PostgreSQL case covered by test_cloud_member_tests. A guard counts only
    test paths that start with its prefix: decoys from a nested module of the same name neither
    make up a short suite nor fail a full one. The exact minimums pass.
    """
    for suite, (prefix, minimum) in ENGINE_GUARDS.items():
      for counts, ignored in [
        ({suite: 0}, ()),
        ({suite: minimum - 1}, ()),
        ({suite: minimum}, (suite,)),
        # A guard that counted only nonignored tests toward the minimum would pass this run.
        ({suite: minimum + 1}, (suite,)),
        ({suite: minimum - 1, f"{suite}_decoy": minimum}, ()),
      ]:
        with self.subTest(suite=suite, counts=counts, ignored=ignored):
          result, commands = self.run_member_packages(
            contracts=("automation_engine",), counts={**ENGINE_MINIMUMS, **counts},
            ignored=ignored)
          self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
          self.assertIn(f"{GUARD_ERROR}: {prefix}\n", result.stdout)
          self.assertEqual(len(commands), 2, "Do not continue after a coverage guard fails")
    # Exactly the minimums with nothing ignored, then beside one ignored decoy per suite.
    for ignored in [(), tuple(ENGINE_DECOYS)]:
      with self.subTest(ignored=ignored):
        result, commands = self.run_member_packages(
          contracts=("automation_engine",),
          counts={**ENGINE_MINIMUMS, **dict.fromkeys(ignored, 1)}, ignored=ignored)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(commands), 4, commands)
        for prefix, minimum in ENGINE_GUARDS.values():
          self.assertIn(f"==> {prefix}: {minimum} selected, 0 ignored (minimum {minimum})",
                        result.stdout)

  def test_cloud_stack_enables_database_automations_after_copying_deploy_env(self):
    """T-OPS-037 (no guarantee id; H48).

    deploy.env ships the automations flag off. Running every step from the deploy.env copy
    through "Replace values in .env" must leave .env with one definition of the flag, `true`, so
    the automation end-to-end cases have a running engine: Compose interpolates a key that .env
    defines twice with its last value, but dotenvy, which host-side tests load .env with, keeps
    the first, so an appended second line would leave the two disagreeing. The steps turn the
    flag on in place, append it only to a deploy.env without it (a Cloud source from before the
    engine) and fail on a deploy.env that defines it twice. The test runs those steps on each of
    the three deploy.env files for lanes with and without Ollama, so they and every step that sets
    the flag must run whenever Compose runs, and no later step may touch .env before "Run
    Docker-Compose" starts the stack.
    docker-compose-ci.yml gives Worker the 21 connections the engine needs and 10 runs per
    automation per minute through CI-only names. Neither the resolved .env nor any value the
    workflow assigns may leave Worker fewer than 16 + APPFLOWY_DATABASE_AUTOMATION_PG_CONNECTIONS
    + 1 connections, or set the rate to anything but the 10 that the end-to-end rate-limit case
    counts on.
    """
    steps = self.job["steps"]
    names = [step.get("name") for step in steps]
    copy = names.index("Copy and rename deploy.env to .env")
    replace = names.index("Replace values in .env")
    compose = names.index("Run Docker-Compose")
    self.assertIn("cp deploy.env .env", steps[copy]["run"].splitlines())
    self.assertLess(copy, replace)
    self.assertLess(replace, compose)
    writers = [index for index, step in enumerate(steps)
               if AUTOMATIONS_FLAG in step_commands(step)]
    self.assertTrue(writers, f"No step sets {AUTOMATIONS_FLAG}")
    self.assertGreater(min(writers), copy, "The flag must be set after deploy.env is copied")
    # The test runs these steps whatever a condition would say. CI must run them too, or a lane
    # could start the stack with deploy.env's false.
    for index in sorted({*range(copy, replace + 1), *writers}):
      self.assertEqual(steps[index].get("if"), steps[compose].get("if"),
                       f"{names[index]} must run whenever the stack starts")
      self.assertIn("run", steps[index], f"{names[index]} must be a script this test can run")
    # Compose reads .env as the steps above leave it, so a later change would go unchecked.
    for step in steps[replace + 1:compose + 1]:
      self.assertNotRegex(step_commands(step), r"\.env\b",
                          f"{step.get('name')}: change .env in \"Replace values in .env\"")
    workflow = WORKFLOW.read_text()
    self.assertEqual(set(workflow_assignments(workflow, AUTOMATIONS_FLAG)), {"true"})
    prepare = steps[copy:replace + 1]
    for ai_on_ollama in ("false", "true"):
      with self.subTest(deploy_env="with the flag off", AI_ON_OLLAMA=ai_on_ollama):
        failed, env = self.run_env_steps(prepare, ai_on_ollama, f"{AUTOMATIONS_FLAG}=false\n")
        self.assertIsNone(failed, env)
        self.assertEqual(dotenv_definitions(env, AUTOMATIONS_FLAG), ["true"],
                         f".env must define {AUTOMATIONS_FLAG} once, as true")
        dotenv = compose_dotenv(env)
        # Compose takes the job's environment over .env, so every value the workflow assigns
        # is a candidate beside the one the resolved .env gives docker-compose-ci.yml.
        candidates = {
          name: [dotenv.get(name) or default, *workflow_assignments(workflow, name)]
          for name, default in CI_COMPOSE_DEFAULTS.items()
        }
        for name in (WORKER_BUDGET, ENGINE_POOL):
          for value in candidates[name]:
            self.assertTrue(value.isdigit(), f"{name} must be a literal integer, not {value!r}")
        needed = WORKER_BASE_CONNECTIONS + max(map(int, candidates[ENGINE_POOL])) + 1
        self.assertGreaterEqual(
          min(map(int, candidates[WORKER_BUDGET])), needed,
          f"{WORKER_BUDGET} must cover {WORKER_BASE_CONNECTIONS} + {ENGINE_POOL} + 1")
        for rate in candidates[WORKER_RATE]:
          self.assertEqual(rate, "10", f"{WORKER_RATE} must stay 10 for the rate-limit e2e case")
      # The workflow also runs Cloud sources from before the engine, whose deploy.env has no
      # flag, in lanes with and without Ollama.
      with self.subTest(deploy_env="without the flag", AI_ON_OLLAMA=ai_on_ollama):
        failed, env = self.run_env_steps(prepare, ai_on_ollama, "")
        self.assertIsNone(failed, env)
        self.assertEqual(dotenv_definitions(env, AUTOMATIONS_FLAG), ["true"],
                         f".env must define {AUTOMATIONS_FLAG} once, as true")
      # Turning both lines on would hide the second definition, so the steps must stop.
      with self.subTest(deploy_env="with the flag twice", AI_ON_OLLAMA=ai_on_ollama):
        failed, output = self.run_env_steps(
          prepare, ai_on_ollama, f"{AUTOMATIONS_FLAG}=false\n" * 2)
        self.assertEqual(failed, "Replace values in .env",
                         f"A second definition of {AUTOMATIONS_FLAG} must fail the step: {output}")

  def run_env_steps(self, steps, ai_on_ollama, flag_lines):
    """Runs the given workflow steps on a deploy.env with Cloud's engine values and the given
    flag lines. Returns (None, the .env they leave), or the first failing step's name and
    output."""
    with tempfile.TemporaryDirectory() as directory:
      Path(directory, "ci-tools").symlink_to(REPO, target_is_directory=True)
      # Cloud's deploy.env sizes the engine's pool and sets the production names of Worker's
      # budget and rate, which docker-compose-ci.yml does not read.
      Path(directory, "deploy.env").write_text(
        flag_lines
        + f"{ENGINE_POOL}=4\n"
        "APPFLOWY_WORKER_DATABASE_MAX_CONNECTIONS=16\n"
        "APPFLOWY_DATABASE_AUTOMATION_RUNS_PER_MINUTE=60\n"
      )
      for step in steps:
        # Secrets are empty outside Actions.
        run = re.sub(r"\$\{\{.*?\}\}", "", step["run"])
        result = subprocess.run(
          ["bash", "-e", "-o", "pipefail", "-c", run], cwd=directory,
          env={**os.environ, "AI_ON_OLLAMA": ai_on_ollama},
          capture_output=True, text=True, timeout=10, check=False,
        )
        if result.returncode != 0:
          return step["name"], f"{result.stdout}{result.stderr}"
      return None, Path(directory, ".env").read_text()

  def test_self_host_status_guard_requires_the_real_audit_case_and_no_ignored_cases(self):
    for options in [
      {"self_host_count": 11},
      {"self_host_audit": False},
      {"self_host_ignored": True},
    ]:
      with self.subTest(options=options):
        result, commands = self.run_member_packages(service="appflowy_cloud_directory_self_host", **options)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::Required SCIM/MCP regression coverage", result.stdout)
        self.assertEqual(len(commands), 2, "Do not execute the self-host suite with incomplete coverage")

  def test_self_host_status_execution_failure_fails_the_job(self):
    result, commands = self.run_member_packages(
      service="appflowy_cloud_directory_self_host", self_host_execution_exit=43)
    self.assertEqual(result.returncode, 43)
    self.assertEqual(len(commands), 3)

  def test_member_package_test_failures_fail_the_job(self):
    result, commands = self.run_member_packages(execution_exit=42)
    self.assertEqual(result.returncode, 42)
    self.assertEqual(len(commands), 4)

  def test_directory_feature_lanes_preserve_source_fixture_and_time_budgets(self):
    hosted = self.lane("appflowy_cloud_member_packages")
    self_host = self.lane("appflowy_cloud_directory_self_host")
    self.assertEqual(self_host["topic"], "Directory self-host contracts")
    self.assertEqual(self_host["cache_group"], "directory-self-host")
    self.assertNotEqual(hosted["cache_group"], self_host["cache_group"])
    self.assertTrue(hosted["cache_writer"])
    self.assertTrue(self_host["cache_writer"])
    self.assertEqual(self_host["test_modules"], "")
    self.assertIn("af-cloud-test-", self.job["runs-on"])
    self.assertEqual(self.job["timeout-minutes"],
                     "${{ matrix.member_shard && needs.request_member_tests.result != 'skipped' "
                     "&& 300 || matrix.timeout_minutes || 60 }}")
    self.assertNotIn("timeout_minutes", self.lane("appflowy_cloud_directory_self_host"))
    steps = self.job["steps"]
    self.assertEqual(next(step for step in steps if step.get("name") == "Run Tests")["timeout-minutes"],
                     "${{ matrix.test_timeout_minutes || 50 }}")
    self.assertEqual(self_host.get("test_timeout_minutes", 50), 50)
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    self.assertEqual(checkout["with"]["repository"], "AppFlowy-IO/AppFlowy-Cloud-Premium")
    self.assertEqual(checkout["with"]["ref"], "${{ needs.image_source.outputs.sha }}")
    self.assertIn("build_self_hosted", self.job["needs"])
    self.assertEqual(len([lane for lane in self.lanes
                         if lane.get("cache_group") == "directory-self-host"]), 1)

  def test_standard_lanes_leave_room_for_an_optional_shared_compiler(self):
    cap = self.job["strategy"]["max-parallel"][3:-2]
    for result, expected in [("skipped", 4), ("success", 3), ("failure", 4)]:
      context = {"needs": {"request_member_tests": {"result": result}}}
      self.assertEqual(evaluate_expression(cap, context), expected)
    self.assertEqual(len({lane["topic"] for lane in self.lanes}), len(self.lanes))

  def test_shared_libraries_run_as_four_shards_of_one_package_selection(self):
    members = [lane for lane in self.lanes
               if lane["test_service"] == "appflowy_cloud_member_packages"]
    self.assertEqual([lane["topic"] for lane in members],
                     [f"Shared libraries {index}" for index in range(1, 5)])
    self.assertEqual([lane["member_shard"] for lane in members],
                     [f"{index}/4" for index in range(1, 5)])
    # The shards differ only in their shard, topic and cache writer: every other setting, and
    # so the package selection and its features, is the same.
    shard_keys = {"topic", "member_shard", "cache_writer"}
    settings = [{key: value for key, value in lane.items() if key not in shard_keys}
                for lane in members]
    self.assertEqual(settings, [settings[0]] * 4)
    self.assertEqual(settings[0]["cache_group"], "members")
    self.assertEqual(settings[0]["test_modules"], "")
    # All four restore the one members cache; only the first saves it.
    self.assertEqual([lane.get("cache_writer", False) for lane in members],
                     [True, False, False, False])
    self.assertEqual([lane for lane in self.lanes if lane.get("cache_group") == "members"], members)
    self.assertEqual([lane for lane in self.lanes if "member_shard" in lane], members)
    run_tests = next(step for step in self.job["steps"] if step.get("name") == "Run Tests")
    self.assertEqual(run_tests["env"]["CLOUD_MEMBER_SHARD"], "${{ matrix.member_shard }}")
    # The shard runner accepts every lane's shard.
    runner = REPO / ".github/scripts/cloud_member_shard_runner.sh"
    for index, lane in enumerate(members, start=1):
      result = subprocess.run([str(runner), "--index"], capture_output=True, text=True,
                              env={**os.environ, "CLOUD_MEMBER_SHARD": lane["member_shard"]})
      self.assertEqual((result.returncode, result.stdout), (0, f"{index}\n"), result.stderr)
    # Every step that sets up the member lane selects it by service, so it applies to each shard.
    for step in self.job["steps"]:
      if "appflowy_cloud_member_packages" in str(step.get("if", "")):
        self.assertNotIn("member_shard", step["if"])
        self.assertNotIn("topic", step["if"])

  def test_prebuilt_pdf_runs_without_application_services(self):
    steps = {step.get("name"): step for step in self.job["steps"]}
    condition = self.job["env"]["CLOUD_NEEDS_SERVICES"]
    for lane in self.lanes:
      for compiler in ("success", "skipped"):
        with self.subTest(topic=lane["topic"], compiler=compiler):
          context = {"matrix": lane, "needs": {"request_member_tests": {"result": compiler}}}
          needs_services = lane.get("member_shard") != "3/4" or compiler != "success"
          self.assertEqual(evaluate_expression(condition[3:-2], context), needs_services)
          context["env"] = {"CLOUD_NEEDS_SERVICES": str(needs_services).lower()}
          for digest in ("", "sha256:" + "1" * 64):
            context["env"]["CLOUD_SERVICE_DIGEST"] = digest
            for name in ("Download Docker Images", "Load Docker Images"):
              self.assertEqual(evaluate_expression(steps[name]["if"], context), needs_services and not digest, name)
            for name in ("Checkout the private producer's runtime helper", "Download native standard services",
                         "Stage the native service executables"):
              self.assertEqual(evaluate_expression(steps[name]["if"], context),
                               needs_services and bool(digest), name)
          for name in ("Run Docker-Compose",
                       "Download the dependency manifest from the private build",
                       "Pull published dependencies with temporary registry credentials",
                       "Wait for Gateway admission", "Wait for MinIO to be ready"):
            self.assertEqual(evaluate_expression(steps[name]["if"], context), needs_services, name)
          if lane.get("member_shard"):
            for name in ("Install isolated test Redis", "Start Search admission test Redis"):
              self.assertEqual(evaluate_expression(steps[name]["if"], context), needs_services, name)
            self.assertTrue(evaluate_expression(steps["Prepare shared library test binaries"]["if"], context))
    self.assertNotIn("if", steps["Run Tests"])
    for name in ("Download the shared member test archive", "Restore the shared member test binaries"):
      self.assertEqual(steps[name]["if"], "env.CLOUD_MEMBER_PREBUILT == 'true'")

  def test_permission_and_space_suites_are_partitioned_without_drops(self):
    lanes = [
      lane for lane in self.lanes
      if lane["test_service"] in {
        "appflowy_cloud_workspace_permissions",
        "appflowy_cloud_workspace_permissions_2",
      }
    ]
    self.assertEqual(
      {lane["topic"] for lane in lanes},
      {"Permissions and spaces", "Permissions and spaces 2"},
    )
    modules = " ".join(lane.get("test_modules", "") for lane in lanes).split()
    self.assertEqual(len(modules), len(set(modules)))
    self.assertIn("workspace::permissions::realtime_enforcement_test", modules)
    self.assertIn("workspace::permissions::share_management", modules)
    self.assertIn("workspace::permissions::page_access", modules)
    self.assertIn("workspace::custom_space_test", modules)

  def test_standalone_target_topic_is_wildcard_and_uses_archive_runner(self):
    standalone = self.lane("appflowy_cloud_standalone_targets")
    self.assertEqual(standalone["test_targets"], "*")
    self.assertIn("cargo metadata --locked --no-deps", render_run_tests(standalone))
    self.assertIn("cloud_test_binaries.py run", render_run_tests(standalone))
    coverage = (REPO / "scripts/check_test_module_coverage.py").read_text()
    self.assertIn('parse_covered_tokens(args.workflow, "test_targets")', coverage)

  def test_only_lanes_with_root_tests_fetch_the_shared_test_archive(self):
    # The archive holds the root Cloud tests only: a package-only lane compiles its own tests
    # and has nothing to run from it.
    steps = {step.get("name"): step for step in self.job["steps"]}
    for name in ("Download shared Cloud test binaries",
                 "Restore and verify shared Cloud test binaries"):
      self.assertEqual(steps[name]["if"], "env.CLOUD_RUN_ROOT == 'true'")
    condition = self.job["env"]["CLOUD_RUN_ROOT"]
    for lane in self.lanes:
      with self.subTest(topic=lane["topic"]):
        runs_root = bool(lane.get("test_root_unit") or lane.get("test_modules")
                         or lane.get("test_targets"))
        self.assertEqual(bool(evaluate_expression(condition[3:-2], {"matrix": lane})), runs_root)
    # The final seeded deletion runs from the archive as well, in the lanes with root modules.
    self.assertTrue(steps["Final seeded account deletion"]["if"]
                    .startswith("matrix.test_modules != '' && "))

  def test_ai_package_runs_on_its_own_runner_apart_from_the_root_ai_modules(self):
    root = self.lane("appflowy_cloud_api")
    package = self.lane("appflowy_cloud_ai_service")
    self.assertEqual((root["topic"], package["topic"]), ("AI and authentication", "AI service"))
    # In one lane the package started only after the root modules, which left it too little of
    # the 50 minutes of "Run Tests" when the model server stalled or slow failing tests were rerun.
    modules = root["test_modules"].split()
    self.assertEqual(modules, ["ai_test", "gotrue", "oidc", "user"])
    self.assertEqual(package["test_modules"], "")
    self.assertEqual([lane["test_service"] for lane in self.lanes if lane.get("test_package_ai")],
                     ["appflowy_cloud_ai_service"])
    # The root modules come from the shared test archive, as in every root lane. Only the
    # package compiles on its runner, with the Cargo cache group it had before the split.
    self.assertNotIn("cache_group", root)
    self.assertEqual((package["cache_group"], package["cache_writer"]), ("ai", True))
    for lane, runs_root in ((root, True), (package, False)):
      context = {"matrix": lane, "needs": {"request_member_tests": {"result": "skipped"}}}
      settings = {name: bool(evaluate_expression(self.job["env"][name].strip()[3:-2], context))
                  for name in ("CLOUD_RUN_ROOT", "CLOUD_COMPILE_TESTS")}
      self.assertEqual(settings, {"CLOUD_RUN_ROOT": runs_root, "CLOUD_COMPILE_TESTS": not runs_root},
                       lane["topic"])
    run_tests = next(step for step in self.job["steps"] if step.get("name") == "Run Tests")
    self.assertEqual(run_tests["env"]["RUN_AI_PACKAGE"], "${{ matrix.test_package_ai == true }}")

    def execute(lane, extra_env):
      with tempfile.TemporaryDirectory() as directory:
        calls = Path(directory) / "cargo-calls"
        docker_calls = Path(directory) / "docker-calls"
        package_secret = Path(directory) / "package-secret"
        fake_cargo = r'''
          cargo() {
            printf '%s\t' "$@" >> "$CARGO_CALLS"
            printf '\n' >> "$CARGO_CALLS"
            if [[ " $* " == *" -p appflowy-ai "* ]]; then
              printf '%s' "${APPFLOWY_GOTRUE_JWT_SECRET:-}" > "$PACKAGE_SECRET"
              return "${MOCK_AI_EXIT:-0}"
            fi
          }
          docker() {
            printf '%s\t' "$@" >> "$DOCKER_CALLS"
            printf '\n' >> "$DOCKER_CALLS"
            printf '%s' "$MOCK_AI_JWT_SECRET"
            return "${MOCK_DOCKER_EXIT:-0}"
          }
        ''' + render_run_tests(lane)
        result = subprocess.run(
          ["bash", "-e", "-o", "pipefail", "-c", fake_cargo],
          env={
            **os.environ,
            "CARGO_CALLS": str(calls),
            "DOCKER_CALLS": str(docker_calls),
            "PACKAGE_SECRET": str(package_secret),
            "MOCK_AI_JWT_SECRET": "ai-container-test-secret",
            "APPFLOWY_GOTRUE_JWT_SECRET": "stale-host-test-secret",
            "CLOUD_RUN_ROOT": "false",
            "RUN_SEARCH_PACKAGE": "false",
            "RUN_AI_PACKAGE": str(lane.get("test_package_ai", False)).lower(),
            "TEST_SKIPS": "",
            "AI_EVALUATOR_OPENAI_API_KEY": "",
            **extra_env,
          },
          capture_output=True,
          text=True,
          check=False,
        )
        commands = calls.read_text().splitlines() if calls.exists() else []
        container_commands = docker_calls.read_text().splitlines() if docker_calls.exists() else []
        secret = package_secret.read_text() if package_secret.exists() else None
        self.assertNotIn("ai-container-test-secret", result.stdout + result.stderr)
        return result, commands, container_commands, secret

    # The root lane runs its modules in order and never the package, whatever image the stack has.
    for from_source in ("true", "false"):
      result, commands, container_commands, secret = execute(root, {"AI_IMAGE_FROM_SOURCE": from_source})
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
      self.assertEqual(len(commands), len(modules))
      for module, command in zip(modules, commands):
        self.assertIn(f"\t{module}::\t", command)
        self.assertNotIn("appflowy-ai", command)
      self.assertEqual(container_commands, [])
      self.assertIsNone(secret)
      self.assertNotIn("appflowy-ai package", result.stdout)
    # No AI archive from the Cloud image build: the package lane has nothing to run.
    result, commands, container_commands, secret = execute(package, {"AI_IMAGE_FROM_SOURCE": "false"})
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    self.assertEqual(commands, [])
    self.assertEqual(container_commands, [])
    self.assertIsNone(secret)
    self.assertIn("was not built from this Cloud source", result.stdout)
    # Partial provider credentials: OpenAI and Anthropic models only, Gemini cases skipped.
    result, commands, container_commands, secret = execute(package, {"AI_IMAGE_FROM_SOURCE": "true", "AI_TEST_HAS_FULL_PROVIDERS": "false"})
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    self.assertEqual(len(commands), 1)
    self.assertIn("-p\tappflowy-ai\t", commands[0])
    self.assertIn("--skip\tcommercial_test\t", commands[0])
    self.assertIn("--skip\tcompletion_test::no_context_test\t", commands[0])
    self.assertTrue(commands[0].endswith("--test-threads=1\t"))
    self.assertIn("::warning::", result.stdout)
    self.assertEqual(container_commands, [
      "compose\t-f\tdocker-compose-ci.yml\texec\t-T\tai\tprintenv\tAPPFLOWY_GOTRUE_JWT_SECRET\t"
    ])
    self.assertEqual(secret, "ai-container-test-secret")
    # Every provider configured: the whole package runs.
    result, commands, _, secret = execute(package, {"AI_IMAGE_FROM_SOURCE": "true", "AI_TEST_HAS_FULL_PROVIDERS": "true"})
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    self.assertEqual(len(commands), 1)
    self.assertNotIn("completion_test::no_context_test", commands[0])
    self.assertNotIn("::warning::", result.stdout)
    self.assertEqual(secret, "ai-container-test-secret")
    # A missing/blank secret or failed container read must stop before package execution.
    for extra in ({"MOCK_AI_JWT_SECRET": ""}, {"MOCK_AI_JWT_SECRET": " \t\n"},
                  {"MOCK_DOCKER_EXIT": "1"}):
      with self.subTest(extra=extra):
        result, commands, _, secret = execute(package, {"AI_IMAGE_FROM_SOURCE": "true", **extra})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(commands, [])
        self.assertIsNone(secret)
        self.assertIn("AI container JWT secret", result.stdout + result.stderr)
    result, commands, _, secret = execute(package, {"AI_IMAGE_FROM_SOURCE": "true", "MOCK_AI_EXIT": "101"})
    self.assertEqual(result.returncode, 101)
    self.assertEqual(len(commands), 1)
    self.assertEqual(secret, "ai-container-test-secret")

  def test_search_admission_has_redis_without_application_consumers(self):
    steps = self.job["steps"]
    start = next(step for step in steps if step.get("name") == "Start Search admission test Redis")
    install = next(step for step in steps if step.get("name") == "Install isolated test Redis")
    for step in (start, install):
      self.assertIn("matrix.test_service == 'appflowy_worker'", step["if"])
      self.assertIn("matrix.test_service == 'appflowy_cloud_member_packages'", step["if"])
      self.assertIn("matrix.test_service == 'appflowy_cloud_directory_self_host'", step["if"])
      self.assertIn("matrix.test_package_search == true", step["if"])
    self.assertIn("--publish 127.0.0.1::6379", start["run"])
    self.assertIn("--maxmemory 512mb --maxmemory-policy noeviction", start["run"])
    self.assertIn("APPFLOWY_TEST_REDIS_URL=redis://127.0.0.1:$fixture_port", start["run"])
    self.assertIn('>> "$GITHUB_ENV"', start["run"])
    self.assertLess(steps.index(start), next(i for i, step in enumerate(steps)
                                          if step.get("name") == "Run Tests"))
    cleanup = next(step for step in steps if step.get("name") == "Stop Search admission test Redis")
    self.assertEqual(cleanup["if"], "always()")
    self.assertIn('docker rm --force --volumes "$SEARCH_ADMISSION_REDIS_CONTAINER"', cleanup["run"])
    member_helper = (REPO / ".github/scripts/cloud_member_tests.sh").read_text()
    self.assertIn("-p appflowy-mcp", member_helper)
    self.assertIn("-p server-infra", member_helper)

  def test_only_search_serves_the_fake_vision_model(self):
    fake_vision_lanes = [lane["test_service"] for lane in self.lanes if lane.get("fake_vision")]
    self.assertEqual(fake_vision_lanes, ["appflowy_cloud_search"])
    self.assertEqual(
      self.job["env"]["APPFLOWY_AI_PROVIDER_REFRESH_INTERVAL_SECS"],
      "${{ matrix.fake_vision == true && '2' || '15' }}",
    )
    steps = self.job["steps"]
    compose = next(step for step in steps if step.get("name") == "Select Docker Compose profiles")
    self.assertIn('export COMPOSE_PROFILES="${COMPOSE_PROFILES:+$COMPOSE_PROFILES,}fake-ai"',
                  compose["run"])
    wait = next(step for step in steps if step.get("name") == "Wait for the fake AI provider")
    # The fake provider also generates images for lanes whose AI runs on Ollama.
    self.assertEqual(wait["if"], "matrix.fake_vision == true || env.AI_ON_OLLAMA == 'true'")
    self.assertIn("curl -fsS http://localhost:4010/health", wait["run"])
    with tempfile.TemporaryDirectory() as directory:
      # Older Cloud sources have no fake provider; the wait must not fail their Search job.
      Path(directory, "docker-compose-ci.yml").write_text("services:\n  appflowy_search:\n")
      result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", wait["run"]],
        cwd=directory,
        capture_output=True,
        text=True,
        check=False,
      )
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
      self.assertIn("skipping", result.stdout)
    self.assertLess(steps.index(compose), steps.index(wait))
    run_tests = next(step for step in steps if step.get("name") == "Run Tests")
    self.assertLess(steps.index(wait), steps.index(run_tests))
    self.assertEqual(run_tests["env"]["APPFLOWY_FAKE_AI_IMAGE_SEARCH_TEST"],
                     "${{ matrix.fake_vision == true }}")

  def test_ollama_lanes_send_ai_calls_to_ollama_over_tailscale(self):
    ollama_lanes = [lane["test_service"] for lane in self.lanes if lane.get("ollama")]
    self.assertEqual(ollama_lanes, [
      "appflowy_cloud_core", "appflowy_cloud_collab", "appflowy_cloud_api",
      "appflowy_cloud_ai_service", "appflowy_cloud_search",
    ])
    self.assertEqual(
      self.job["env"]["CI_OLLAMA_BASE_URL"],
      "${{ matrix.ollama == true && vars.CI_OLLAMA_BASE_URL || '' }}",
    )
    steps = self.job["steps"]
    names = [step.get("name") for step in steps]
    decide = next(step for step in self.image_source["steps"] if step.get("id") == "ollama")
    self.assertEqual(self.image_source["outputs"]["ollama_available"], "${{ steps.ollama.outputs.enabled }}")
    join = steps[names.index("Join the tailnet that serves Ollama")]
    check = steps[names.index("Check that Ollama answers over the tailnet")]
    point = steps[names.index("Point the AI at Ollama")]
    recover = steps[names.index("Check the Ollama chat slot")]
    for step in (check, point):
      self.assertEqual(step["if"], "env.AI_ON_OLLAMA == 'true'")
    for enabled in (True, False):
      for connected in (True, False):
        self.assertEqual(evaluate_expression(join["if"], {
          "env": {"AI_ON_OLLAMA": str(enabled).lower()},
          "inputs": {"ollama_on_runner_network": connected},
        }), enabled and not connected)
    self.assertEqual(recover["if"], "env.AI_ON_OLLAMA == 'true' && env.OLLAMA_EMBEDDINGS_ONLY != 'true'")
    self.assertIn("warmup+=(--embedding-warmup-only)", point["run"])
    self.assertIn('"${warmup[@]}"', point["run"])
    self.assertTrue(recover["continue-on-error"])
    self.assertIn("ci-tools/.github/scripts/ollama_chat_slot.py", recover["run"])
    release = steps[names.index("Check the Ollama chat slot before releasing the runner")]
    self.assertEqual(release["run"], recover["run"])
    self.assertEqual(release["if"], f"always() && {recover['if']} && steps.integration_ci_tools.outcome == 'success'")
    self.assertEqual(steps[names.index("Checkout CI tools")]["id"], "integration_ci_tools")
    self.assertTrue(join["uses"].startswith("tailscale/github-action@"))
    self.assertEqual(join["with"], {
      "oauth-client-id": "${{ secrets.TS_OAUTH_CLIENT_ID }}",
      "oauth-secret": "${{ secrets.TS_OAUTH_SECRET }}",
      "tags": "tag:ci",
    })
    self.assertIn("script/ci/configure_ollama_ai.py", point["run"])
    self.assertIn('--ollama-url "$CI_OLLAMA_BASE_URL"', point["run"])
    # nginx sends /ai to the web frontend, so the Admin AI API is called on Cloud's own port.
    self.assertIn("--cloud-url http://localhost:8000", point["run"])
    order = [names.index(name) for name in (
      "Checkout Private Repo", "Join the tailnet that serves Ollama",
      "Check that Ollama answers over the tailnet", "Checkout CI tools", "Check the Ollama chat slot",
      "Replace values in .env", "Run Docker-Compose",
      "Wait for the fake AI provider", "Point the AI at Ollama", "Run Tests",
      "Check the Ollama chat slot before releasing the runner",
    )]
    self.assertEqual(order, sorted(order))
    # Paid provider keys are blanked, and the fake provider generates images.
    env_step = steps[names.index("Replace values in .env")]
    self.assertIn('if [[ "$AI_ON_OLLAMA" == true ]]; then', env_step["run"])
    self.assertIn("AI_OPENAI_API_KEY ANTHROPIC_API_KEY", env_step["run"])
    compose = steps[names.index("Select Docker Compose profiles")]
    self.assertIn('[ "$AI_ON_OLLAMA" = "true" ]', compose["run"])

    def decide_with(base_url, client_id, secret, has_script, content="", connected=False, fails=False):
      with tempfile.TemporaryDirectory() as directory:
        if has_script:
          Path(directory, "script/ci").mkdir(parents=True)
          Path(directory, "script/ci/configure_ollama_ai.py").write_text(content)
        output = Path(directory, "github-output")
        configured = render_expression(decide["env"]["CONFIGURED"], {
          "inputs": {"ollama_on_runner_network": connected},
          "vars": {"CI_OLLAMA_BASE_URL": base_url},
          "secrets": {"TS_OAUTH_CLIENT_ID": client_id, "TS_OAUTH_SECRET": secret},
        }).lower()
        result = subprocess.run(
          ["bash", "-e", "-o", "pipefail", "-c", decide["run"]], cwd=directory,
          env={**os.environ, "GITHUB_OUTPUT": str(output), "CONFIGURED": configured,
               "RUNNER_NETWORK": str(connected).lower()},
          capture_output=True, text=True, check=False,
        )
        if fails:
          self.assertNotEqual(result.returncode, 0)
          self.assertIn("::error::", result.stdout)
          self.assertFalse(output.exists())
          return
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return output.read_text().strip(), result.stdout

    url = "https://models.example.invalid/v1"
    self.assertEqual(decide_with(url, "", "", True, connected=True)[0], "enabled=true")
    self.assertEqual(decide_with(url, "", "", True, "--embedding-warmup-only", connected=True)[0],
                     "separate_embeddings=true\nenabled=true")
    decide_with("", "", "", True, connected=True, fails=True)
    decide_with(url, "", "", False, connected=True, fails=True)
    self.assertEqual(decide_with(url, "id", "secret", True)[0], "enabled=true")
    self.assertEqual(decide_with(url, "id", "secret", True, "--embedding-warmup-only")[0],
                     "separate_embeddings=true\nenabled=true")
    unconfigured, output = decide_with("", "id", "secret", True)
    self.assertEqual(unconfigured, "enabled=false")
    self.assertIn("::warning::", output)
    self.assertEqual(decide_with(url, "id", "", True)[0], "enabled=false")
    self.assertEqual(decide_with(url, "", "secret", True)[0], "enabled=false")
    old_source, output = decide_with(url, "id", "secret", False)
    self.assertEqual(old_source, "enabled=false")
    self.assertIn("predates", output)

    # The Ollama rerun wrapper comes from the same tools checkout as the other lanes.
    tools = steps[names.index("Checkout CI tools")]
    self.assertNotIn("if", tools)

    # On Ollama, every test that calls a provider and the package's grader use Ollama, and the
    # whole package runs: every model a test names falls back to Ollama's model. In the lanes that
    # grade answers, every command runs through retry_failed_tests.py, so a test that fails once
    # is rerun.
    rerun_lanes = [lane["test_service"] for lane in self.lanes if lane.get("rerun_on_ollama")]
    self.assertEqual(rerun_lanes, [
      "appflowy_cloud_api", "appflowy_cloud_ai_service", "appflowy_cloud_search",
    ])
    self.assertEqual(steps[names.index("Run Tests")]["env"]["RERUN_ON_OLLAMA"],
                     "${{ matrix.rerun_on_ollama == true }}")
    skips = "--skip\tai_test::grading_root\t--skip\tcompletion_test::grading_package\t"

    def first_attempts_on_ollama(service):
      lane = self.lane(service)
      result, calls = self.run_tests_with_a_flaky_cargo(service, {
        "CLOUD_RUN_ROOT": "false", "RUN_SEARCH_PACKAGE": "false",
        "RUN_AI_PACKAGE": str(lane.get("test_package_ai", False)).lower(),
        "TEST_SKIPS": "", "AI_IMAGE_FROM_SOURCE": "true", "AI_TEST_HAS_FULL_PROVIDERS": "false",
        "AI_EVALUATOR_OPENAI_API_KEY": "paid-key", "AI_ON_OLLAMA": "true",
        "RERUN_ON_OLLAMA": str(lane.get("rerun_on_ollama", False)).lower(),
        "CI_OLLAMA_BASE_URL": url, "CI_OLLAMA_CHAT_MODEL": "qwen3.5:4b",
      })
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
      self.assertNotIn("::warning::", result.stdout)
      self.assertNotIn("paid-key", calls)
      self.assertNotIn("graded by a model", calls)
      commands = calls.splitlines()
      first_attempts = [command for command in commands if "\t--exact\t" not in command]
      reruns = [command for command in commands if "\t--exact\t" in command]
      self.assertTrue(all(skips in command for command in first_attempts), first_attempts)
      # Each command's failed test was rerun on its own, passed, and is reported.
      self.assertEqual(len(reruns), len(first_attempts))
      self.assertTrue(all(command.endswith("\t--exact\tai_test::flaky\t") for command in reruns))
      self.assertEqual(result.stdout.count("::warning title=Passed on a rerun::"),
                       len(first_attempts))
      return result, first_attempts

    # The root modules call the provider themselves; their process gets no OpenAI key.
    modules = self.lane("appflowy_cloud_api")["test_modules"].split()
    result, first_attempts = first_attempts_on_ollama("appflowy_cloud_api")
    self.assertEqual(len(first_attempts), len(modules))
    root_env = f"{url}||ollama|qwen3.5:4b|qwen3.5:4b|none"
    self.assertTrue(all(command.startswith(root_env + "\t") for command in first_attempts))
    self.assertNotIn("appflowy-ai", result.stdout)
    # The package lane runs the package alone, and its answer grader uses Ollama too.
    result, first_attempts = first_attempts_on_ollama("appflowy_cloud_ai_service")
    self.assertIn("against Ollama (qwen3.5:4b)", result.stdout)
    self.assertEqual(len(first_attempts), 1)
    package_env = f"{url}|ollama|ollama|qwen3.5:4b|qwen3.5:4b|none"
    self.assertTrue(first_attempts[0].startswith(package_env + "\t"), first_attempts[0])
    # Every package test binary runs, so one rerun covers all of their failures.
    self.assertIn("-p\tappflowy-ai\t--no-fail-fast\t--\t", first_attempts[0])
    self.assertNotIn("no_context_test", first_attempts[0])

  def test_only_lanes_using_ollama_queue_across_runs_and_monitor_their_tests(self):
    policy = self.job["concurrency"]
    self.assertEqual(policy["queue"], "max")
    self.assertFalse(policy["cancel-in-progress"])
    shell = next(step["shell"] for step in self.job["steps"] if step.get("name") == "Run Tests")
    self.assertEqual(shell, "python3 -IB ci-tools/.github/scripts/ollama_chat_slot.py {0}")
    independent_groups = {}
    ollama_groups = set()
    for run, attempt in [(1, 1), (1, 2), (2, 1)]:
      for source_available in ("false", "true"):
        for lane in self.lanes:
          context = {
            "matrix": lane, "github": {"run_id": run, "run_attempt": attempt},
            "needs": {"image_source": {"outputs": {"ollama_available": source_available}}},
          }
          enabled = render_expression(self.job["env"]["AI_ON_OLLAMA"], context)
          uses_ollama = bool(lane.get("ollama")) and source_available == "true"
          self.assertEqual(enabled, str(uses_ollama).lower())
          group = render_expression(policy["group"], context).lower()
          if uses_ollama:
            ollama_groups.add(group)
          else:
            owner = (run, attempt, lane["topic"])
            self.assertEqual(independent_groups.setdefault(group, owner), owner)
    self.assertEqual(len(ollama_groups), 1)
    self.assertTrue(ollama_groups.isdisjoint(independent_groups))

  def test_embedding_only_suites_share_a_queue_separate_from_chat_on_capable_sources(self):
    groups = {}
    for lane in self.lanes:
      if not lane.get("ollama"):
        continue
      for run in (1, 2):
        context = {
          "matrix": lane, "github": {"run_id": run, "run_attempt": 1},
          "needs": {"image_source": {"outputs": {
            "ollama_available": "true", "separate_embeddings": "true",
          }}},
        }
        group = render_expression(self.job["concurrency"]["group"], context)
        groups.setdefault(group, set()).add(lane["test_service"])
        mode = render_expression(self.job["env"]["OLLAMA_EMBEDDINGS_ONLY"], context)
        self.assertEqual(mode, "true" if group.endswith("-embeddings") else "false")
    self.assertEqual(groups, {
      "cloud-integration-ollama-embeddings": {"appflowy_cloud_collab"},
      "cloud-integration-ollama": {
        "appflowy_cloud_core", "appflowy_cloud_api", "appflowy_cloud_ai_service", "appflowy_cloud_search",
      },
    })

  def test_ollama_lanes_that_grade_no_answers_do_not_rerun_failed_tests(self):
    # The collab lane only embeds with Ollama, so a flaky test fails it as on hosted providers.
    url = "http://100.64.0.7:11434/v1"
    result, calls = self.run_tests_with_a_flaky_cargo("appflowy_cloud_collab", {
      "CLOUD_RUN_ROOT": "false", "RUN_SEARCH_PACKAGE": "false", "RUN_AI_PACKAGE": "false",
      "TEST_SKIPS": "", "AI_EVALUATOR_OPENAI_API_KEY": "paid-key", "AI_ON_OLLAMA": "true",
      "RERUN_ON_OLLAMA": "false", "CI_OLLAMA_BASE_URL": url, "CI_OLLAMA_CHAT_MODEL": "qwen3.5:4b",
    })
    self.assertEqual(result.returncode, 101, result.stdout + result.stderr)
    self.assertNotIn("Passed on a rerun", result.stdout)
    commands = calls.splitlines()
    self.assertEqual(len(commands), 1, commands)
    self.assertTrue(commands[0].startswith(f"{url}||ollama|qwen3.5:4b|qwen3.5:4b|none\t"),
                    commands[0])
    self.assertIn("\tcollab::\t", commands[0])
    self.assertIn("--skip\tai_test::grading_root\t", commands[0])
    self.assertNotIn("paid-key", calls)

  def run_tests_with_a_flaky_cargo(self, service, env):
    """Runs a lane's "Run Tests" step with `cargo` on PATH, so retry_failed_tests.py reaches it
    too. The fake records its environment and arguments, and fails a test on a first attempt that
    passes when rerun. Returns the step's result and the recorded calls, one line per call."""
    run = render_run_tests(self.lane(service))
    with tempfile.TemporaryDirectory() as directory:
      calls = Path(directory) / "cargo-calls"
      fake_bin = Path(directory, "bin")
      fake_bin.mkdir()
      fake_cargo = fake_bin / "cargo"
      fake_cargo.write_text(textwrap.dedent(r'''
        #!/usr/bin/env bash
        printf '%s|%s|%s|%s|%s|%s\t' "$OPENAI_BASE_URL" "${OPENAI_API_KEY:-}" "$AI_OPENAI_API_KEY" \
          "$AI_TEST_CHAT_MODEL" "$AI_TEST_JUDGE_MODEL" "$AI_TEST_JUDGE_REASONING_EFFORT" >> "$CARGO_CALLS"
        printf '%s\t' "$@" >> "$CARGO_CALLS"
        printf '\n' >> "$CARGO_CALLS"
        echo "     Running tests/main.rs (target/debug/deps/main-0123456789abcdef)"
        if [[ " $* " == *" --exact "* ]]; then
          echo "test ai_test::flaky ... ok"
          echo "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out"
        else
          echo "test ai_test::flaky ... FAILED"
          echo "test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out"
          exit 101
        fi
      ''').lstrip())
      fake_cargo.chmod(0o755)
      scripts = Path(directory, "ci-tools/.github/scripts")
      scripts.mkdir(parents=True)
      (scripts / "retry_failed_tests.py").symlink_to(REPO / ".github/scripts/retry_failed_tests.py")
      fake = "docker() { printf 'ai-container-test-secret'; }\n" + run
      # The Cloud source lists the tests a small local model cannot pass reliably.
      Path(directory, "script/ci").mkdir(parents=True)
      Path(directory, "script/ci/ollama_skipped_tests.txt").write_text(
        "# graded by a model\n\nai_test::grading_root\ncompletion_test::grading_package"
      )
      result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", fake], cwd=directory,
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}",
             "CARGO_CALLS": str(calls), **env},
        capture_output=True, text=True, check=False,
      )
      return result, calls.read_text() if calls.exists() else ""


class PublishedGatewayWorkflowTests(unittest.TestCase):
  def test_manifest_is_a_prerequisite_for_fanout_and_failure_is_reported(self):
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    for job in ("request_member_tests", "verify_test_module_coverage", "build_self_hosted"):
      self.assertIn("published_images", jobs[job]["needs"], job)
    for job in ("cache-contracts", "cache-observability", "presentation-contracts",
                "presentation-acceptance"):
      self.assertIn("verify_test_module_coverage", jobs[job]["needs"], job)
    self.assertIn("needs.published_images.result == 'success'", jobs["test"]["if"])
    self.assertIn("published_images", jobs["results"]["needs"])

  def test_public_image_jobs_have_no_image_export_or_public_artifact_upload(self):
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    for job in ("published_images", "test", "presentation-acceptance"):
      for step in jobs[job]["steps"]:
        self.assertNotIn("upload-artifact", step.get("uses", ""))
        self.assertNotRegex(step.get("run", ""), r"\bdocker\s+(?:image\s+)?(?:save|export|push)\b")
        if step.get("uses", "").startswith("actions/download-artifact"):
          self.assertEqual(step["with"]["repository"], "AppFlowy-IO/AppFlowy-Cloud-Premium")
          self.assertIn("runner.temp", step["with"]["path"])
        if "cache@" in step.get("uses", ""):
          paths = str(step.get("with", {}).get("path", ""))
          self.assertNotRegex(paths, r"\.docker|/var/lib/(docker|containerd)|RUNNER_TEMP|runner\.temp|\.tar")
    self.assertEqual(set(jobs["published_images"]["outputs"]),
                     {"artifact", "run_id", "request_id", "builder_sha", "manifest_digest"})
    self.assertIn("published_images", jobs["build_self_hosted"]["needs"])
    waiter = next(step for step in jobs["build_self_hosted"]["steps"] if step.get("id") == "images")
    for variable, output in (("PRIVATE_BUILD_RUN_ID", "run_id"), ("PRIVATE_MANIFEST_NAME", "artifact"),
                             ("PRIVATE_BUILD_REQUEST", "request_id"), ("PRIVATE_BUILDER_SHA", "builder_sha"),
                             ("PRIVATE_MANIFEST_DIGEST", "manifest_digest")):
      self.assertEqual(waiter["env"][variable], "${{ needs.published_images.outputs." + output + " }}")

  @classmethod
  def setUpClass(cls):
    workflow = yaml.safe_load(WORKFLOW.read_text())
    cls.steps = workflow["jobs"]["test"]["steps"]

  def step(self, name):
    return next(step for step in self.steps if step.get("name") == name)

  def test_published_gateway_preserves_source_image_artifacts_and_provenance(self):
    self.assertNotIn("companion-gateway-image", WORKFLOW.read_text())
    self.assertNotIn("script/ci/gateway_fixture.py", WORKFLOW.read_text())
    download = self.step("Download Docker Images")
    self.assertIn("download_cloud_build_artifacts.py images", download["run"])
    self.assertEqual(download["env"]["PRIVATE_BUILD_RUN_ID"], "${{ needs.build_self_hosted.outputs.run_id }}")
    load = self.step("Load Docker Images")["run"]
    for service in ("cloud", "worker", "search", "mcp"):
      self.assertIn(f"gunzip -c appflowy_{service}.tar.gz | docker load", load)
    self.assertIn("if [[ -f appflowy_ai.tar.gz ]]; then", load)
    self.assertIn("gunzip -c appflowy_ai.tar.gz | docker load", load)
    compose = self.step("Run Docker-Compose")["run"]
    self.assertNotIn("export APPFLOWY_CLOUD_GATEWAY_VERSION=", compose)
    self.assertIn("export APPFLOWY_AI_VERSION=latest-amd64", compose)
    self.assertIn("export APPFLOWY_AI_VERSION=0.13.2-amd64", compose)

  def test_manual_builder_override_is_explicit_and_automatic_requests_keep_main(self):
    workflow = yaml.safe_load(WORKFLOW.read_text())
    # PyYAML treats the unquoted YAML1.1 key `on` as True.
    triggers = workflow.get("on", workflow.get(True))
    self.assertEqual(triggers["workflow_call"]["inputs"]["image_workflow_ref"]["default"], "main")
    self.assertIs(triggers["workflow_call"]["inputs"]["ollama_on_runner_network"]["default"], False)
    request = next(step for step in workflow["jobs"]["build_self_hosted"]["steps"]
                   if step.get("id") == "images")
    self.assertEqual(request["env"]["IMAGE_WORKFLOW_REF"],
                     "${{ github.event_name == 'workflow_dispatch' && inputs.image_workflow_ref || 'main' }}")
    self.assertNotIn("concurrency", workflow)  # Private caller owns the run.

  def test_registry_inputs_are_scoped_to_preparation(self):
    credentials = {"REGISTRY_USER": "${{ secrets.DOCKER_HUB_USERNAME }}",
                   "REGISTRY_TOKEN": "${{ secrets.DOCKER_HUB_ACCESS_TOKEN }}"}
    for name in ("Stage the native service executables", "Pull the isolated Redis fixture"):
      self.assertEqual(self.step(name)["env"], credentials)
    redis = self.step("Start Search admission test Redis")
    self.assertEqual(redis["if"], self.step("Pull the isolated Redis fixture")["if"])
    self.assertIn("--pull=never", redis["run"])
    self.assertNotIn("REGISTRY_TOKEN", str(redis))
    prepare = self.step("Pull published dependencies with temporary registry credentials")
    compose = self.step("Run Docker-Compose")
    self.assertIn("--compose-fixtures", prepare["run"])
    self.assertEqual(prepare["env"], dict(credentials, **compose["env"]))
    self.assertEqual(compose["env"], {"COMPOSE_PROFILES": "${{ steps.profiles.outputs.active }}"})

  def test_compose_starts_with_the_run_lock_and_propagates_registry_failures(self):
    step = self.step("Run Docker-Compose")
    prepare = self.step("Download the dependency manifest from the private build")
    self.assertIn("download_cloud_build_artifacts.py manifest", prepare["run"])
    self.assertEqual(prepare["env"]["PRIVATE_BUILD_RUN_ID"], "${{ needs.published_images.outputs.run_id }}")
    self.assertEqual(prepare["env"]["PRIVATE_MANIFEST_NAME"], "${{ needs.published_images.outputs.artifact }}")
    script = step["run"].replace("${{ matrix.test_service }}", "core")
    script = script.replace("${{ matrix.fake_vision == true }}", "false")
    for status, native in ((0, False), (24, False), (0, True), (24, True)):
      with self.subTest(status=status, native=native), tempfile.TemporaryDirectory() as directory:
        lock = '{"services":{"appflowy_billing":{"image":"billing@sha256:' + "a" * 64 + '"}}}'
        private = Path(directory, "private-dependencies")
        private.mkdir()
        (private / "published-images.json").write_text(lock)
        Path(directory, "ci-tools").symlink_to(REPO, target_is_directory=True)
        if native:
          Path(directory, "hub-fixtures.json").write_text('{"services":{}}')
        mocks = """
          sudo() { :; }
          docker() {
            if [[ "$*" == *" up "* ]]; then
              [[ "$*" == "compose -f docker-compose-ci.yml -f $RUNNER_TEMP/private-dependencies/published-images.json$OVERLAY up -d --no-build --quiet-pull" ]] || return 80
              [[ "$(cat "$RUNNER_TEMP/private-dependencies/published-images.json")" == "$PUBLISHED_IMAGES" ]] || return 81
              touch "$RUNNER_TEMP/started"
              echo "$PUBLISHED_IMAGES" >&2
              echo "no space left on device" >&2
              return "$PULL_EXIT"
            fi
          }
        """
        result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", mocks + script],
                                cwd=directory, capture_output=True, text=True,
                                env={**os.environ, "PUBLISHED_IMAGES": lock, "RUNNER_TEMP": directory,
                                     "CLOUD_SERVICE_DIGEST": "sha256:" + "1" * 64 if native else "",
                                     "OVERLAY": f" -f {directory}/hub-fixtures.json -f {directory}/native-services.json" if native else "",
                                     "PULL_EXIT": str(status), "AI_ON_OLLAMA": "false"})
        self.assertTrue(Path(directory, "started").is_file())
        self.assertNotIn(lock, result.stdout + result.stderr)
        self.assertNotIn("no space left on device", result.stdout + result.stderr)
        self.assertEqual("insufficient disk space" in result.stdout, status != 0)
        self.assertFalse(list(Path(directory).glob("compose.*")))
        self.assertEqual(result.returncode, status, result.stderr)


if __name__ == "__main__":
  unittest.main()

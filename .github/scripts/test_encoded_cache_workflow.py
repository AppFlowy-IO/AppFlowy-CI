"""Exercise cache-suite discovery and result reporting from the actual CI workflow."""

import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml

import native_contract_plan as plan


WORKFLOW = Path(__file__).resolve().parents[1] / "workflows/cloud_integration_ci.yaml"
SUITE_FILES = (
    "script/test_encoded_cache.sh",
    "script/test_encoded_cache_dashboard.py",
    "script/test_encoded_cache_compose.py",
)
PHASE_MANIFEST = "script/cache_test_phases.json"
SUPPORTED_PHASES = {"schema_version": 1, "phases": ["cache", "permission"]}
SHARDED_PHASES = {"schema_version": 2, "phases": ["cache", "permission"], "permission_shards": 4}
CACHE_JOBS = ("cache-contracts", "cache-observability")
REPORTED_JOBS = (
    "image_source",
    "build_self_hosted",
    "verify_test_module_coverage",
    "test",
    "published_images",
    "presentation-contracts",
    "presentation-acceptance",
    *CACHE_JOBS,
)


def step_by_id(job, step_id):
    return next(step for step in job["steps"] if step.get("id") == step_id)


def evaluate(expression, matrix, private=False, writer=True):
    """Evaluate a job's `${{ }}` matrix expression with GitHub's operators and functions."""
    source = re.fullmatch(r"\$\{\{(.*)\}\}", expression.strip(), re.DOTALL)[1]
    source = source.replace("needs.verify_test_module_coverage.outputs.private_contracts", repr(str(private).lower()))
    source = source.replace("env.CLOUD_CACHE_WRITE", repr(str(writer).lower()))
    source = re.sub(r"\bmatrix\.(\w+)", r"matrix.get('\1')", source)
    source = re.sub(r"!(?!=)", " not ", source.replace("&&", " and ").replace("||", " or "))
    functions = {
        "format": lambda template, *values: re.sub(
            r"\{(\d+)\}", lambda match: str(values[int(match[1])]), template),
        "startsWith": lambda text, prefix: str(text or "").lower().startswith(prefix.lower()),
    }
    return eval(source, {"__builtins__": {}}, {"matrix": matrix, **functions})


def run_step(step, directory, **extra_env):
    """Run the checked-in script without GitHub services or inherited credentials."""
    output = directory / "github-output"
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(directory / "github-summary"),
        **extra_env,
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    outputs = {}
    if output.exists():
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return result, outputs


class EncodedCacheWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(WORKFLOW.read_text())
        cls.jobs = cls.workflow["jobs"]

    def detect_suite(self, files, manifest=None):
        step = step_by_id(self.jobs["verify_test_module_coverage"], "encoded_cache")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for file in files:
                path = directory / file
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture\n")
            if manifest is not None:
                path = directory / PHASE_MANIFEST
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(manifest)
            return run_step(step, directory)

    def test_ai_fixture_checks_are_optional_for_old_refs_and_enforced_when_present(self):
        step = next(item for item in self.jobs["cache-observability"]["steps"]
                    if item.get("name") == "Verify deterministic AI web-search fixture when available")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            result, _ = run_step(step, directory)
            self.assertEqual(result.returncode, 0, result.stderr)
            test = directory / "script/ci/test_ai_web_search_fixture.py"
            test.parent.mkdir(parents=True)
            test.write_text("import unittest\nclass Fixture(unittest.TestCase):\n"
                            "    def test_contract(self): self.fail('fixture regression')\n")
            result, _ = run_step(step, directory)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("fixture regression", result.stderr)

    def test_older_cloud_ref_explicitly_disables_absent_suite(self):
        result, outputs = self.detect_suite(())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs.get("enabled"), "false")
        self.assertEqual(json.loads(outputs["phases"]), ["all"])
        self.assertEqual(outputs["permission_shards"], "0")

    def test_complete_suite_is_enabled(self):
        result, outputs = self.detect_suite(SUITE_FILES)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs.get("enabled"), "true")
        self.assertEqual(json.loads(outputs["phases"]), ["all"])
        self.assertEqual(outputs["permission_shards"], "0")

    def test_supported_source_phases_run_once_each(self):
        result, outputs = self.detect_suite(SUITE_FILES, json.dumps(SUPPORTED_PHASES))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs.get("enabled"), "true")
        self.assertEqual(json.loads(outputs["phases"]), ["cache", "permission"])
        self.assertEqual(outputs["permission_shards"], "0")

    def test_schema_two_sources_declare_their_permission_shards(self):
        for shards in range(2, 9):
            with self.subTest(shards=shards):
                result, outputs = self.detect_suite(
                    SUITE_FILES, json.dumps({**SHARDED_PHASES, "permission_shards": shards}))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(outputs.get("enabled"), "true")
                self.assertEqual(json.loads(outputs["phases"]), ["cache", "permission"])
                self.assertEqual(outputs["permission_shards"], str(shards))

    def test_incomplete_or_unsupported_phase_manifests_fail_closed(self):
        without_shards = {key: value for key, value in SHARDED_PHASES.items()
                          if key != "permission_shards"}
        manifests = (
            "{invalid json", "null", "[]", '"cache"', "{}",
            json.dumps({**SUPPORTED_PHASES, "schema_version": 2}),
            json.dumps({**SUPPORTED_PHASES, "schema_version": True}),
            json.dumps({**SUPPORTED_PHASES, "schema_version": 1.0}),
            json.dumps({**SUPPORTED_PHASES, "phases": ["cache"]}),
            json.dumps({**SUPPORTED_PHASES, "phases": ["permission"]}),
            json.dumps({**SUPPORTED_PHASES, "phases": ["cache", "cache", "permission"]}),
            json.dumps({**SUPPORTED_PHASES, "phases": ["all", "cache", "permission"]}),
            json.dumps({**SUPPORTED_PHASES, "phases": ["permission", "cache"]}),
            json.dumps({**SUPPORTED_PHASES, "phases": ["cache", "permission", "unknown"]}),
            json.dumps({**SUPPORTED_PHASES, "unknown": True}),
            # Schema 1 cannot declare shards, and schema 2 must declare from 2 to 8.
            json.dumps({**SUPPORTED_PHASES, "permission_shards": 4}),
            json.dumps(without_shards),
            *(json.dumps({**SHARDED_PHASES, "permission_shards": shards})
              for shards in (0, 1, 9, -4, True, 4.0, "4", None, [4])),
            json.dumps({**SHARDED_PHASES, "schema_version": 2.0}),
            json.dumps({**SHARDED_PHASES, "schema_version": 3}),
            json.dumps({**SHARDED_PHASES, "phases": ["cache"]}),
            json.dumps({**SHARDED_PHASES, "phases": ["permission", "cache"]}),
            json.dumps({**SHARDED_PHASES, "phases": ["all", "cache", "permission"]}),
            json.dumps({**SHARDED_PHASES, "unknown": True}),
        )
        for manifest in manifests:
            with self.subTest(manifest=manifest):
                result, outputs = self.detect_suite(SUITE_FILES, manifest)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotEqual(outputs.get("enabled"), "true")
                self.assertNotIn("phases", outputs)
                self.assertNotIn("permission_shards", outputs)

    def test_phase_manifest_without_its_suite_fails_instead_of_skipping(self):
        for count in range(len(SUITE_FILES)):
            for files in itertools.combinations(SUITE_FILES, count):
                for manifest in (SUPPORTED_PHASES, SHARDED_PHASES):
                    with self.subTest(files=files, manifest=manifest):
                        result, outputs = self.detect_suite(files, json.dumps(manifest))
                        self.assertNotEqual(result.returncode, 0)
                        self.assertNotEqual(outputs.get("enabled"), "true")

    def test_every_partial_suite_fails_instead_of_silently_skipping(self):
        for count in range(1, len(SUITE_FILES)):
            for files in itertools.combinations(SUITE_FILES, count):
                with self.subTest(files=files):
                    result, outputs = self.detect_suite(files)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotEqual(outputs.get("enabled"), "true")

    def test_detection_and_jobs_use_the_private_cloud_checkout(self):
        verification = self.jobs["verify_test_module_coverage"]
        detection = step_by_id(verification, "encoded_cache")
        self.assertEqual(detection["working-directory"], "appflowy-cloud-premium")
        self.assertEqual(
            verification["outputs"]["encoded_cache_available"],
            "${{ steps.encoded_cache.outputs.enabled }}",
        )
        self.assertEqual(
            verification["outputs"]["encoded_cache_matrix"],
            "${{ steps.plan.outputs.matrix }}",
        )
        selection = step_by_id(verification, "plan")
        self.assertEqual(selection["env"]["AVAILABLE_PHASES"],
                         "${{ steps.encoded_cache.outputs.phases }}")
        self.assertEqual(selection["env"]["PERMISSION_SHARDS"],
                         "${{ steps.encoded_cache.outputs.permission_shards }}")
        private_checkout = next(
            step for step in verification["steps"]
            if step.get("with", {}).get("repository") == "AppFlowy-IO/AppFlowy-Cloud-Premium"
        )
        for name in CACHE_JOBS:
            with self.subTest(job=name):
                job = self.jobs[name]
                dependencies = job["needs"]
                if isinstance(dependencies, str):
                    dependencies = [dependencies]
                self.assertIn("verify_test_module_coverage", dependencies)
                self.assertIn(
                    "needs.verify_test_module_coverage.outputs.encoded_cache_available == 'true'",
                    job["if"],
                )
                self.assertEqual(set(dependencies), {"image_source", "verify_test_module_coverage"})
                if name == "cache-contracts":
                    self.assertIn("needs.verify_test_module_coverage.outputs.run_cache", job["if"])
                checkout = next(
                    step for step in job["steps"]
                    if step.get("with", {}).get("repository")
                    == "AppFlowy-IO/AppFlowy-Cloud-Premium"
                )
                self.assertEqual(checkout["with"]["ref"], private_checkout["with"]["ref"])
                self.assertEqual(checkout["with"]["token"], "${{ github.token }}")
                self.assertNotIn("continue-on-error", job)

    def test_parallel_cache_contracts_keep_database_locale_and_test_runner(self):
        job = self.jobs["cache-contracts"]
        self.assertEqual(evaluate(job["services"]["postgres"]["image"], {}), "pgvector/pgvector:pg15")
        self.assertEqual(evaluate(job["services"]["postgres"]["image"], {}, private=True), "")
        self.assertIn("5432:5432", job["services"]["postgres"]["ports"])
        self.assertEqual(str(job["env"]["APPFLOWY_CACHE_TEST_THREADS"]), "4")
        self.assertEqual(str(job["env"]["SQLX_OFFLINE"]).lower(), "true")
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("protobuf-compiler", commands)
        self.assertIn("redis-server", commands)
        self.assertIn("locale-gen en_US.UTF-8", commands)
        runner = next(
            step for step in job["steps"]
            if "bash script/test_encoded_cache.sh" in step.get("run", "")
        )
        self.assertNotIn("continue-on-error", runner)
        self.assertNotIn("|| true", runner["run"])

    def test_matrix_requires_both_phases_without_cancelling_or_combining_their_work(self):
        job = self.jobs["cache-contracts"]
        self.assertIs(job["strategy"]["fail-fast"], False)
        self.assertEqual(job["strategy"]["matrix"], {
            "include": "${{ fromJSON(needs.verify_test_module_coverage.outputs.encoded_cache_matrix) }}",
        })
        self.assertEqual(job["env"]["APPFLOWY_CACHE_TEST_PHASE"], "${{ matrix.phase }}")
        self.assertEqual(job["env"]["APPFLOWY_PERMISSION_OWNER_SHARD"], "${{ matrix.shard }}")
        self.assertNotIn("continue-on-error", job)
        self.assertTrue(all("continue-on-error" not in step for step in job["steps"]))
        cache = next(step for step in job["steps"]
                     if step.get("uses", "").startswith("Swatinem/rust-cache@"))
        self.assertEqual(cache["with"]["key"], "encoded-cache-parallel-ci-${{ matrix.phase }}")
        runner = next(step for step in job["steps"]
                      if "bash script/test_encoded_cache.sh" in step.get("run", ""))
        self.assertEqual(runner["run"].strip(), "bash script/test_encoded_cache.sh")
        # The existing required dependency consumes GitHub's aggregate matrix result.
        self.assertIn("cache-contracts", self.jobs["results"]["needs"])
        self.assertEqual(self.aggregate({"cache-contracts": "failure"}), "failure")
        self.assertEqual(self.aggregate({"cache-contracts": "cancelled"}), "cancelled")

    def test_each_planned_job_keeps_its_name_budget_shard_and_cache_writer(self):
        job = self.jobs["cache-contracts"]
        cache = next(step for step in job["steps"]
                     if step.get("uses", "").startswith("Swatinem/rust-cache@"))
        def planned(phases, shards):
            return [{key: value for key, value in entry.items() if key != "slot"}
                    for entry in plan.matrix_entries(phases, shards)]
        expected = {
            # (name, timeout minutes, saves the phase's Cargo snapshot)
            (("phase", "cache"),): ("Cache and snapshot recovery", 180, True),
            (("phase", "permission"),): ("Permission contracts", 300, True),
            (("phase", "all"),): ("Cache, snapshot and permission contracts (all)", 180, True),
        }
        for index in range(1, 5):
            expected[(("phase", "permission"), ("shard", f"{index}/4"))] = (
                f"Permission contracts ({index}/4)", 120, index == 1)
        entries = (planned(["cache", "permission"], 4) + planned(["cache", "permission"], 0)
                   + planned(["all"], 0))
        self.assertEqual({tuple(entry.items()) for entry in entries}, set(expected))
        for entry in entries:
            with self.subTest(entry=entry):
                name, timeout, saves = expected[tuple(entry.items())]
                self.assertEqual(evaluate(job["name"], entry), name)
                self.assertEqual(evaluate(job["timeout-minutes"], entry), timeout)
                self.assertEqual(evaluate(job["timeout-minutes"], entry, private=True),
                                 140 if entry.get("shard") else 320 if entry["phase"] == "permission" else 200)
                self.assertIs(evaluate(cache["with"]["save-if"], entry), saves)
                self.assertFalse(evaluate(cache["with"]["save-if"], entry, writer=False))
                self.assertEqual(evaluate(job["env"]["APPFLOWY_PERMISSION_OWNER_SHARD"], entry),
                                 entry.get("shard"))
        # Eight shards stay within the 120-minute budget and keep one cache writer.
        eight = planned(["cache", "permission"], 8)[1:]
        self.assertEqual([evaluate(cache["with"]["save-if"], entry) for entry in eight],
                         [True] + [False] * 7)
        self.assertEqual({evaluate(job["timeout-minutes"], entry) for entry in eight}, {120})

    def test_failed_contracts_can_preserve_dependencies_without_expanding_the_cache(self):
        job = self.jobs["cache-contracts"]
        cache = next(step for step in job["steps"]
                     if step.get("uses", "").startswith("Swatinem/rust-cache@"))
        inputs = cache["with"]
        self.assertEqual(str(inputs["cache-on-failure"]).lower(), "true")
        self.assertNotIn("shared-key", inputs)
        keys = {inputs["key"].replace("${{ matrix.phase }}", phase)
                for phase in ("cache", "permission", "all")}
        self.assertEqual(len(keys), 3, "each phase must retain its own immutable snapshot")
        # Permission shards share their phase's one key; only the first shard saves it.
        self.assertEqual(inputs["key"], "encoded-cache-parallel-ci-${{ matrix.phase }}")
        self.assertIn("env.CLOUD_CACHE_WRITE == 'true' &&", inputs["save-if"])
        for name in job["env"]:
            # rust-cache hashes CARGO*/RUST* variables into the key; a shard must not change it.
            if name.startswith(("CARGO", "CC", "CFLAGS", "CXX", "CMAKE", "RUST")):
                self.assertNotIn("matrix.shard", str(job["env"][name]))
        for option in ("cache-workspace-crates", "cache-all-crates"):
            self.assertEqual(str(inputs.get(option, False)).lower(), "false")
        self.assertNotIn("cache-directories", inputs)
        runner = next(step for step in job["steps"]
                      if "bash script/test_encoded_cache.sh" in step.get("run", ""))
        self.assertEqual(runner["if"], "needs.verify_test_module_coverage.outputs.private_contracts != 'true'")
        forwarded = next(step for step in job["steps"] if step.get("uses", "").endswith("/native-contract"))
        self.assertEqual(forwarded["if"], "needs.verify_test_module_coverage.outputs.private_contracts == 'true'")

    def test_image_gate_requires_the_private_self_hosted_build(self):
        gate = self.jobs["test"]
        self.assertTrue({"image_source", "build_self_hosted"}.issubset(gate["needs"]))
        self.assertIn("needs.build_self_hosted.result == 'success'", gate["if"])
        self.assertNotIn("builder", self.jobs["image_source"].get("outputs", {}))
        for job in ("build_test_binaries", "build_cloud", "build_worker", "build_search", "build_mcp"):
            with self.subTest(job=job):
                self.assertNotIn(job, self.jobs)
        workflow_text = WORKFLOW.read_text()
        self.assertNotIn("image_builder", workflow_text)
        self.assertNotIn("CLOUD_IMAGE_BUILD_RUNNER", workflow_text)
        self.assertNotIn("github-hosted", workflow_text)

    def test_observability_runs_both_checks_with_verified_prometheus(self):
        job = self.jobs["cache-observability"]
        self.assertEqual(job["env"]["PROMETHEUS_VERSION"], "2.55.1")
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("sha256sum --check --strict", commands)
        self.assertIn("promtool", commands)
        for script in SUITE_FILES[1:]:
            runner = next(
                step for step in job["steps"]
                if f"python3 {script}" in step.get("run", "")
            )
            self.assertNotIn("continue-on-error", runner)
            self.assertNotIn("|| true", runner["run"])

    def test_notification_waits_for_every_gate_and_reports_aggregated_result(self):
        job = self.jobs["results"]
        self.assertTrue(set(REPORTED_JOBS).issubset(job["needs"]))
        self.assertIn("!cancelled()", job["if"])
        result = step_by_id(job, "result")
        self.assertEqual(result["env"]["NEEDS_JSON"], "${{ toJSON(needs) }}")
        self.assertIn('[[ "$RESULT" == success ]]', job["steps"][-1]["run"])
        self.assertEqual(job["steps"][-1]["env"]["RESULT"], "${{ steps.result.outputs.status }}")

    def aggregate(self, overrides, plan=None):
        needs = {job: {"result": "success"} for job in REPORTED_JOBS}
        needs["verify_test_module_coverage"]["outputs"] = plan or {}
        for job, result in overrides.items():
            needs[job]["result"] = result
        step = step_by_id(self.jobs["results"], "result")
        with tempfile.TemporaryDirectory() as temporary:
            result, outputs = run_step(step, Path(temporary), NEEDS_JSON=json.dumps(needs))
        self.assertEqual(result.returncode, 0, result.stderr)
        return outputs.get("status")

    def test_selection_distinguishes_intended_and_unexpected_skips(self):
        for job, capability, selection in (("cache-contracts", "encoded_cache_available", "run_cache"),
                                           ("presentation-acceptance", "presentation_available", "run_presentation")):
            for run, status in (("true", "failure"), ("false", "success")):
                with self.subTest(job=job, run=run):
                    self.assertEqual(self.aggregate({job: "skipped"}, {capability: "true", selection: run}), status)

    def test_contract_failures_override_successful_integration_tests(self):
        for job in (*CACHE_JOBS, "presentation-contracts"):
            with self.subTest(job=job):
                self.assertEqual(self.aggregate({job: "failure"}), "failure")

    def test_private_build_failure_cannot_report_success_for_skipped_tests(self):
        self.assertEqual(self.aggregate({"build_self_hosted": "failure", "test": "skipped"}),
                         "failure")

    def test_manifest_failure_survives_sibling_cancellations_and_skips(self):
        for result in ("failure", "timed_out"):
            with self.subTest(result=result):
                self.assertEqual(self.aggregate({"published_images": result, "test": "skipped",
                                                 "cache-contracts": "cancelled"}), "failure")

    def test_absent_legacy_suite_does_not_fail_successful_integration_tests(self):
        self.assertEqual(self.aggregate({job: "skipped" for job in CACHE_JOBS}), "success")

    def test_setup_and_build_failures_cannot_be_hidden_by_skipped_tests(self):
        for job in ("image_source", "published_images", "build_self_hosted", "verify_test_module_coverage"):
            with self.subTest(job=job):
                self.assertEqual(
                    self.aggregate({job: "failure", "test": "skipped"}), "failure"
                )

    def test_cancellation_is_reported_unless_another_gate_failed(self):
        self.assertEqual(self.aggregate({"cache-contracts": "cancelled"}), "cancelled")
        self.assertEqual(
            self.aggregate({"cache-contracts": "cancelled", "test": "failure"}), "failure"
        )

    def test_skipped_coverage_cannot_pass_with_successful_integration_tests(self):
        self.assertEqual(self.aggregate({"verify_test_module_coverage": "skipped"}), "failure")

    def test_integration_result_is_preserved_when_other_gates_succeed(self):
        for result in ("success", "failure", "cancelled", "skipped"):
            with self.subTest(result=result):
                self.assertEqual(self.aggregate({"test": result}), result)


if __name__ == "__main__":
    unittest.main()

"""Exercise the common compiler cache using only synthetic jobs and a fake CLI."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

import cloud_cache_stats as report

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "actions/cloud-compiler-cache"


class CompilerCacheTest(unittest.TestCase):
    def test_compilers_share_one_pinned_install_and_protect_snapshot_writes(self):
        action = yaml.safe_load((ACTION / "action.yml").read_text())
        install = next(s for s in action["runs"]["steps"] if s["id"] == "install")
        self.assertEqual(install["if"], "steps.local.outputs.available != 'true'")
        self.assertRegex(install["uses"], r"^mozilla-actions/sccache-action@[0-9a-f]{40}$")
        self.assertEqual(install["with"], {"version": "v0.20.1", "disable_annotations": True})
        for file in ("cloud_integration_ci.yaml", "cloud_commercial_integration_ci.yaml"):
            with self.subTest(file=file):
                workflow = yaml.safe_load((ROOT / "workflows" / file).read_text())
                self.assertEqual(workflow["env"]["CLOUD_CACHE_WRITE"],
                                 "${{ github.event_name == 'push' && github.ref == 'refs/heads/main' && inputs.pr_ref == github.sha }}")
                for job in workflow["jobs"].values():
                    for step in job.get("steps", []):
                        if step.get("uses", "").startswith("Swatinem/rust-cache@"):
                            self.assertIn("env.CLOUD_CACHE_WRITE == 'true'", step["with"]["save-if"])
                job = workflow["jobs"]["test"]
                steps = job["steps"]
                checkout = next(s for s in steps if s.get("with", {}).get("path") == "ci-tools")
                self.assertEqual(checkout["with"]["ref"], "${{ job.workflow_sha }}")
                setup = next(s for s in steps if s.get("id") == "sccache_config")
                cargo = next(s for s in steps if s.get("id") == "cargo_cache")
                summary = next(s for s in steps if "cloud_cache_stats.py" in s.get("run", ""))
                self.assertEqual(job["env"]["RUSTC_WRAPPER"], "")
                self.assertEqual(setup["uses"], "./ci-tools/.github/actions/cloud-compiler-cache")
                self.assertLess(steps.index(checkout), steps.index(setup))
                self.assertLess(steps.index(cargo), steps.index(setup))
                self.assertLess(steps.index(setup), steps.index(summary))
                self.assertIs(cargo["with"]["cache-targets"], False)
                self.assertIs(cargo["with"]["cache-bin"], False)
                self.assertEqual(cargo["with"]["save-if"], summary["env"]["CACHE_WRITER"])
                self.assertEqual(setup.get("if"), cargo.get("if"))

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cli = self.root / "sccache"
        self.cli.write_text("""#!/bin/bash
echo "$1 $SCCACHE_GHA_ENABLED $SCCACHE_GHA_RW_MODE" >> calls
if [[ "$1" == --start-server && "$FAIL_START" == true ]]; then echo 'fake-token'; exit 1; fi
if [[ "$1" == --show-stats ]]; then echo "$STATS"; fi
""")
        self.cli.chmod(0o700)
        sleep = self.root / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        sleep.chmod(0o700)
        self.env = {"PATH": f"{self.root}:/usr/bin:/bin", "GITHUB_OUTPUT": "output",
                    "GITHUB_ACTION_PATH": str(ACTION),
                    "GITHUB_ENV": "env", "LOCAL_CACHE": "false", "INSTALL_OUTCOME": "success",
                    "CLOUD_CACHE_WRITE": "false", "ACTIONS_RUNTIME_TOKEN": "fake-token",
                    "ACTIONS_RESULTS_URL": "https://example.invalid/cache"}

    def start(self, **extra):
        # Map the VM's absolute path to an isolated fake binary.
        script = (ACTION / "start.sh").read_text().replace("/opt/ci-sccache/bin/sccache", str(self.cli))
        result = subprocess.run(["bash", "-c", script], cwd=self.root, env={**self.env, **extra},
                                capture_output=True, text=True, check=True, timeout=10)
        settings = (self.root / "env").read_text()
        self.assertNotIn("fake-token", result.stdout + result.stderr + settings)
        return settings

    def test_seed_bypasses_github_credentials(self):
        settings = self.start(LOCAL_CACHE="true", INSTALL_OUTCOME="skipped", ACTIONS_RUNTIME_TOKEN="")
        self.assertIn(f"RUSTC_WRAPPER={ACTION / 'disk-rustc.sh'}", settings)
        self.assertIn("SCCACHE_GHA_ENABLED=false", settings)
        self.assertNotIn("SCCACHE_GHA_RW_MODE", settings)
        self.assertIn("backend=disk", (self.root / "output").read_text())

    def test_disk_compiler_preserves_arguments_and_flags_but_drops_cargo_preferences(self):
        wrapper = self.root / "wrapper"
        wrapper.write_text((ACTION / "disk-rustc.sh").read_text().replace(
            "/opt/ci-sccache/bin/sccache", str(self.cli)))
        wrapper.chmod(0o700)
        self.cli.write_text("""#!/bin/sh
set -eu
test -z "${CARGO_TERM_COLOR+x}${CARGO_NET_GIT_FETCH_WITH_CLI+x}"
test "$SCCACHE_DIR" = /cache
test "$RUSTFLAGS" = "-C opt-level=1"
printf '%s\\n' "$@"
""")
        env = {**self.env, "CARGO_TERM_COLOR": "always", "CARGO_NET_GIT_FETCH_WITH_CLI": "true",
               "SCCACHE_DIR": "/cache", "RUSTFLAGS": "-C opt-level=1"}
        for args in (["rustc", "input with spaces", "--crate-type=lib"], ["--show-stats"]):
            result = subprocess.run([wrapper, *args], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.splitlines(), args)

    def test_missing_disk_wrapper_leaves_cargo_usable(self):
        settings = self.start(LOCAL_CACHE="true", GITHUB_ACTION_PATH=str(self.root))
        self.assertEqual(settings, "RUSTC_WRAPPER=\n")
        self.assertFalse((self.root / "calls").exists())

    def test_unseeded_pull_requests_only_read(self):
        settings = self.start()
        self.assertIn("RUSTC_WRAPPER=sccache\n", settings)
        self.assertIn("SCCACHE_GHA_RW_MODE=READ_ONLY", settings)
        self.assertIn("SCCACHE_IDLE_TIMEOUT=14400", settings)
        self.assertIn("--start-server true READ_ONLY", (self.root / "calls").read_text())
        self.assertIn("backend=github", (self.root / "output").read_text())

    def test_main_can_warm_the_remote_cache(self):
        self.assertIn("SCCACHE_GHA_RW_MODE=READ_WRITE", self.start(CLOUD_CACHE_WRITE="true"))

    def test_missing_v2_credentials_and_failed_installs_do_not_start_a_server(self):
        for reason in ({"ACTIONS_RESULTS_URL": ""}, {"ACTIONS_RUNTIME_TOKEN": ""}, {"INSTALL_OUTCOME": "failure"}):
            self.assertEqual(set(self.start(**reason).splitlines()), {"RUSTC_WRAPPER="})
            self.assertFalse((self.root / "calls").exists())

    def test_failed_start_retries_once_and_disables_the_wrapper(self):
        self.assertEqual(self.start(FAIL_START="true"), "RUSTC_WRAPPER=\n")
        self.assertEqual((self.root / "calls").read_text().count("--start-server"), 2)
        self.assertFalse((self.root / "output").exists())

    def test_real_summary_entrypoint_handles_empty_and_missing_statistics(self):
        stats = {"compile_requests": 6, "cache_hits": {"counts": {"Rust": 2, "C": 1}},
                 "cache_misses": {"counts": {"Rust": 1}}, "cache_timeouts": 1,
                 "cache_read_errors": 2, "cache_write_errors": 0, "requests_not_cacheable": 2,
                 "compiler_write_duration": {"secs": 3, "nanos": 500000000}}
        for data, message in ((stats, "| 3 | 1 | 75.0% | 2 | 1 |"), ({"compile_requests": 0}, "No hit rate"),
                              ({}, "statistics unavailable")):
            env = {**self.env, "CACHE_BACKEND": "disk", "RUSTC_WRAPPER": str(self.cli), "CACHE_GROUP": "unit",
                   "CARGO_CACHE_HIT": "false", "CACHE_WRITER": "false", "GITHUB_STEP_SUMMARY": "summary",
                   "STATS": json.dumps({"stats": data, "cache_location": "private-location"})}
            result = subprocess.run(["python3", "-IB", report.__file__], cwd=self.root, env=env,
                                    capture_output=True, check=True, text=True)
            self.assertIn(message, result.stdout)
            self.assertIn(message, (self.root / "summary").read_text())
            self.assertNotIn("private-location", result.stdout)


if __name__ == "__main__":
    unittest.main()

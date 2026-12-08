import os
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

import yaml
from request_image_build import GitHubAPIError
from request_native_contract import run_contract


class NativeContractDispatchTests(unittest.TestCase):
    def test_only_the_dispatched_run_supplies_the_result(self):
        calls = []
        states = iter([{"status": "queued"}, {"status": "completed", "conclusion": "success"}])

        def request(method, path, data=None):
            calls.append((method, path, data))
            return {"workflow_run_id": 17} if method == "POST" else next(states)

        with patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}):
            run_contract({"source_sha": "a" * 40}, request=request, wait=lambda _: None)
        self.assertTrue(calls[0][2]["return_run_details"])
        self.assertEqual(calls[0][2]["ref"], "main")
        self.assertTrue(all(path.endswith("/runs/17") for _, path, _ in calls[1:]))

    def test_new_run_can_be_temporarily_invisible_without_redispatch(self):
        calls = []
        def request(method, path, data=None):
            calls.append(method)
            if method == "POST":
                return {"workflow_run_id": 17}
            if len(calls) == 2:
                raise GitHubAPIError(method, path, status=404)
            return {"status": "completed", "conclusion": "success"}

        run_contract({"source_sha": "b" * 40}, request=request, wait=lambda _: None)
        self.assertEqual(calls, ["POST", "GET", "GET"])

    def test_inaccessible_run_raises_after_initial_visibility_window(self):
        clock = [0]
        def request(method, path, data=None):
            if method == "POST":
                return {"workflow_run_id": 17}
            raise GitHubAPIError(method, path, status=404)
        def wait(seconds):
            clock[0] += seconds

        with self.assertRaises(GitHubAPIError):
            run_contract({"source_sha": "b" * 40}, request=request, wait=wait, now=lambda: clock[0])
        self.assertEqual(clock[0], 180)

    def test_child_failure_fails_the_parents_named_job(self):
        def request(method, path, data=None):
            return {"workflow_run_id": 17} if method == "POST" else {"status": "completed", "conclusion": "failure"}

        with patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}), self.assertRaisesRegex(RuntimeError, "failure"):
            run_contract({"source_sha": "a" * 40}, request=request)

    def test_forwarding_skips_all_hosted_test_steps_and_postgres(self):
        jobs = yaml.safe_load((Path(__file__).resolve().parents[1] / "workflows/cloud_integration_ci.yaml").read_text())["jobs"]
        for name in ("cache-contracts", "presentation-acceptance"):
            with self.subTest(name=name):
                job = jobs[name]
                guard = "needs.verify_test_module_coverage.outputs.private_contracts"
                for step in job["steps"]:
                    condition = step["if"]
                    forwarded = step.get("name") in ("Checkout private dispatch helper", "Run the contract on the private runner pool")
                    self.assertIn(guard + (" == 'true'" if forwarded else " != 'true'"), condition)
                self.assertIn(guard + " != 'true'", job["services"]["postgres"]["image"])


# Stands in for the follower: it records the signal that would make it cancel its private run.
FOLLOWER = """import signal, sys, time
def cancel(signum, _frame):
    open("cancelled", "w").write(str(signum))
    sys.exit(128 + signum)
for sig in (signal.SIGINT, signal.SIGTERM):
    signal.signal(sig, cancel)
open("ready", "w").write("ready")
time.sleep(60)
"""


def wait_for(path, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return True
        time.sleep(0.05)
    return False


class CancellationTests(unittest.TestCase):
    """GitHub cancels a run step by sending SIGINT, then SIGTERM, to the step's shell only."""

    def follower_steps(self):
        steps = []
        for path in sorted((Path(__file__).resolve().parents[1] / "workflows").glob("*.y*ml")):
            if "request_native_contract.py" not in path.read_text():
                continue
            for name, job in yaml.safe_load(path.read_text())["jobs"].items():
                steps += [(f"{path.name}:{name}", step["run"]) for step in job["steps"]
                          if "request_native_contract.py" in step.get("run", "")]
        return steps

    def test_a_cancelled_step_reaches_the_follower(self):
        steps = self.follower_steps()
        self.assertEqual(len(steps), 2)
        for job, run in steps:
            with self.subTest(job=job), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                follower = root / "contract-dispatch/.github/scripts/request_native_contract.py"
                follower.parent.mkdir(parents=True)
                follower.write_text(FOLLOWER)
                # A script file, as on a runner. bash -c runs a lone command in place of the shell,
                # which would hide the problem, so run_step cannot be used here.
                (root / "step.sh").write_text(run + "\n")
                shell = subprocess.Popen(["bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
                                         cwd=root, start_new_session=True)
                try:
                    self.assertTrue(wait_for(root / "ready", 10))
                    shell.send_signal(signal.SIGINT)
                    self.assertTrue(wait_for(root / "cancelled", 5), "the follower never saw the cancel")
                finally:
                    # Without exec the follower outlives its shell, as it does on a runner. macOS
                    # refuses to signal a group whose processes have all exited.
                    try:
                        os.killpg(shell.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    shell.wait()

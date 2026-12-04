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

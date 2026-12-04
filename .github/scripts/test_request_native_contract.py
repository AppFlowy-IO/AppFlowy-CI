import unittest
from unittest.mock import patch
from pathlib import Path

import yaml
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

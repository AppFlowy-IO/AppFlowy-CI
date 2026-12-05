"""The private image build compiles the contract tests once; the contract runs follow it."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

import request_image_build as build
from test_pr_cleanup_workflows import evaluate_expression, render_expression
from test_request_image_build import REQUEST_ID, SHA, FakeGitHub


JOBS = yaml.safe_load(
    (Path(__file__).resolve().parents[1] / "workflows/cloud_integration_ci.yaml").read_text())["jobs"]
REQUEST = {"source_sha": SHA, "request_id": REQUEST_ID}


class RequestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = patch.dict(os.environ, {
            "GITHUB_OUTPUT": str(Path(directory.name) / "output"),
            "GITHUB_STEP_SUMMARY": str(Path(directory.name) / "summary"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.github = FakeGitHub()

    def dispatched(self, **options):
        """Complete one request and return the inputs of its only dispatch."""
        build.request_build(SHA, REQUEST_ID, request=self.github.request,
                            now=lambda: self.github.elapsed, wait=self.github.wait, **options)
        (dispatch,) = [payload for method, path, payload in self.github.calls
                       if method == "POST" and path.endswith("/dispatches")]
        return dispatch["inputs"]

    def test_an_ordinary_build_from_main_is_asked_for_the_contract_tests(self):
        # The request completes with the images alone: the archive is never required.
        self.assertEqual(self.dispatched(contract_binaries=True),
                         {**REQUEST, "contract_binaries": "true"})

    def test_other_builds_are_not_asked(self):
        self.assertEqual(self.dispatched(), REQUEST)

    def test_a_builder_override_is_not_asked_for_an_archive_no_contract_run_would_use(self):
        self.assertEqual(self.dispatched(contract_binaries=True, image_workflow_ref="fix/builder"),
                         REQUEST)

    def test_a_commercial_build_is_not_asked(self):
        self.github.artifacts = [{"name": name, "expired": False} for name in
                                 ("commercial-cloud-images", "commercial-service-images")]
        self.assertEqual(self.dispatched(contract_binaries=True, commercial=True),
                         {**REQUEST, "commercial": "true"})

    @patch.object(build, "request_build")
    def test_the_workflow_setting_reaches_the_request(self, request):
        for setting, expected in (("true", True), ("false", False), (None, False)):
            environment = {"SOURCE_SHA": SHA, "GITHUB_RUN_ID": "1234", "GITHUB_RUN_ATTEMPT": "2"}
            if setting is not None:
                environment["CONTRACT_BINARIES"] = setting
            with self.subTest(setting=setting), patch.object(build.signal, "signal"), \
                    patch.dict(os.environ, environment, clear=True):
                build.main()
                self.assertIs(request.call_args.kwargs["contract_binaries"], expected)


class WorkflowTests(unittest.TestCase):
    def test_the_build_is_asked_exactly_when_the_contracts_run_on_the_private_pool(self):
        request = next(step for step in JOBS["published_images"]["steps"] if step.get("id") == "images")
        private = JOBS["verify_test_module_coverage"]["outputs"]["private_contracts"]
        for ref in ("refs/heads/main", "refs/heads/fix/builder"):
            for setting in ("enabled", ""):
                context = {"github": {"ref": ref}, "vars": {"APPFLOWY_PRIVATE_CONTRACTS": setting}}
                with self.subTest(ref=ref, setting=setting):
                    asked = render_expression(request["env"]["CONTRACT_BINARIES"], context).lower()
                    self.assertEqual(asked, render_expression(private, context))
                    self.assertEqual(asked == "true", ref.endswith("/main") and setting == "enabled")

    def test_the_contracts_follow_the_image_build_whatever_its_result(self):
        job = JOBS["cache-contracts"]
        self.assertEqual(job["needs"], ["verify_test_module_coverage", "image_source", "build_self_hosted"])

        def runs(cancelled=False, plan=None, **results):
            needs = {name: {"result": results.get(name, "success")} for name in job["needs"]}
            needs["verify_test_module_coverage"]["outputs"] = {
                "encoded_cache_available": "true", "run_cache": "true", **(plan or {})}
            return bool(evaluate_expression(job["if"], {"needs": needs, "cancelled": cancelled}))

        self.assertTrue(runs())
        for result in ("failure", "skipped", "cancelled"):
            with self.subTest(result=result):
                # The contracts load no image. Their own prerequisites stay required.
                self.assertTrue(runs(build_self_hosted=result))
                self.assertFalse(runs(verify_test_module_coverage=result))
                self.assertFalse(runs(image_source=result))
        self.assertFalse(runs(cancelled=True))
        self.assertFalse(runs(plan={"run_cache": "false"}))
        self.assertFalse(runs(plan={"encoded_cache_available": "false"}))


if __name__ == "__main__":
    unittest.main()

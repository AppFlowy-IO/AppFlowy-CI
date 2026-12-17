"""The private caller owns both contract jobs. No hosted polling job is needed."""

from pathlib import Path
import os
import subprocess
import tempfile
import unittest

import yaml

from test_pr_cleanup_workflows import evaluate_expression, event_context


WORKFLOW = Path(__file__).resolve().parents[1] / "workflows/cloud_integration_ci.yaml"


class DirectContractTests(unittest.TestCase):
    def test_guest_code_is_pinned_to_the_default_branch_before_allocating_a_runner(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        job = workflow["jobs"]["verify_test_module_coverage"]
        step = next(step for step in job["steps"] if step.get("id") == "guest")
        self.assertEqual(step["env"]["DEFAULT_BRANCH"], "${{ github.event.repository.default_branch }}")
        self.assertEqual(job["outputs"]["guest_tools_sha"], "${{ steps.guest.outputs.sha }}")
        sha = "a" * 40
        stub = """
        gh() {
          case "$2" in
            repos/Cloud/commits/main) echo "$SHA" ;;
            repos/Cloud/contents/.github/actions?ref="$SHA") echo "$AVAILABLE" ;;
            *) return 7 ;;
          esac
        }
        """
        for flag, available, result in [("", "true", "true"), ("", "false", "false"),
                                        ("disabled", "true", "false"), ("", "garbage", None)]:
            with self.subTest(flag=flag, available=available), tempfile.TemporaryDirectory() as root:
                output = Path(root, "output")
                cmd = subprocess.run(["bash", "-c", stub + step["run"]], capture_output=True,
                                     env={"GITHUB_OUTPUT": str(output), "GITHUB_REPOSITORY": "Cloud",
                                          "DEFAULT_BRANCH": "main", "CONTRACTS": flag, "SHA": sha,
                                          "AVAILABLE": available, "PATH": os.environ["PATH"]})
                if result is None:
                    self.assertNotEqual(cmd.returncode, 0)
                else:
                    self.assertEqual(cmd.returncode, 0, cmd.stderr)
                    self.assertIn("enabled=" + result, output.read_text())
                    if result == "true":
                        self.assertIn("sha=" + sha, output.read_text())

    def test_guest_jobs_use_only_trusted_runner_tools_and_no_host_services(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        for name in ("cache-contracts", "presentation-acceptance"):
            with self.subTest(name=name):
                job = workflow["jobs"][name]
                self.assertEqual(job["permissions"], {"actions": "read", "contents": "read"})
                self.assertNotIn("dispatches", str(job))
                self.assertNotIn("request_native_contract", str(job))
                guard = "needs.verify_test_module_coverage.outputs.private_contracts"
                for step in job["steps"][:-2]:
                    self.assertIn(guard + " != 'true'", step["if"])
                self.assertIn(guard + " != 'true'", job["services"]["postgres"]["image"])
                tools, guest = job["steps"][-2:]
                self.assertEqual(tools["if"], guard + " == 'true'")
                self.assertEqual(guest["if"], tools["if"])
                self.assertEqual(tools["with"]["ref"], "${{ needs.verify_test_module_coverage.outputs.guest_tools_sha }}")
                self.assertEqual(tools["with"]["path"], "runner-tools")
                self.assertFalse(tools["with"]["persist-credentials"])
                self.assertEqual(guest["uses"], "./runner-tools/.github/actions/native-contract")
                self.assertEqual(guest["with"]["ci_sha"], "${{ job.workflow_sha }}")
                self.assertEqual(guest["with"]["source_sha"], "${{ needs.image_source.outputs.sha }}")
                if name == "cache-contracts":
                    self.assertNotIn("secrets.", str(guest))
                    self.assertEqual(guest["with"]["phase"], "${{ matrix.phase }}")
                else:
                    self.assertEqual(guest["with"]["manifest_run_id"], "${{ needs.published_images.outputs.run_id }}")
                    self.assertEqual(guest["with"]["phase"], "presentation")

    def test_architecture_and_hosted_fallback(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        for name in ("cache-contracts", "presentation-acceptance"):
            job = workflow["jobs"][name]
            for private in ("true", "false"):
                for published in ("true", "false"):
                    with self.subTest(name=name, private=private, published=published):
                        context = event_context(workflow)
                        context["matrix"] = {"phase": "cache", "slot": 0}
                        context["needs"] = {"verify_test_module_coverage": {"outputs": {
                            "private_contracts": private, "presentation_images": published}}}
                        labels = evaluate_expression(job["runs-on"].strip()[3:-2], context)
                        group = evaluate_expression(job["concurrency"]["group"].strip()[3:-2], context)
                        if private == "false":
                            self.assertEqual(labels, ["ubuntu-24.04" if name == "presentation-acceptance" else "ubuntu-latest"])
                            self.assertTrue(group.startswith("hosted-"))
                        elif name == "presentation-acceptance" and published == "true":
                            self.assertIn("appflowy-docker-amd64", labels)
                            self.assertEqual(group, "private-presentation-framework")
                        else:
                            self.assertIn("appflowy-docker-host", labels)
                            self.assertEqual(group, "private-contract-atom-0")

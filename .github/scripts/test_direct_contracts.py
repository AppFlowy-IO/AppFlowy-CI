"""The private caller owns the contract jobs. No hosted polling job is needed."""

from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

import yaml

from test_pr_cleanup_workflows import evaluate_expression, event_context


WORKFLOW = Path(__file__).resolve().parents[1] / "workflows/cloud_integration_ci.yaml"


class DirectContractTests(unittest.TestCase):
    def test_all_cloud_jobs_target_the_private_pool_including_fallbacks(self):
        for path in WORKFLOW.parent.glob("cloud_*.yaml"):
            workflow = yaml.safe_load(path.read_text())
            context = event_context(workflow)
            context["needs"] = {"verify_test_module_coverage": {"outputs": {}}}
            for name, job in workflow["jobs"].items():
                with self.subTest(workflow=path.name, job=name):
                    role = "control"
                    if name in ("setup", "published_images", "build_self_hosted"):
                        role = "wait"
                    if name in ("test", "cache-contracts", "cache-observability",
                                "presentation-contracts", "presentation-acceptance"):
                        role = "test"
                    expr = job["runs-on"]
                    self.assertNotIn("ubuntu-", expr)
                    labels = evaluate_expression(expr.strip()[3:-2], context)
                    self.assertEqual([labels] if isinstance(labels, str) else labels,
                                     [f"af-cloud-{role}-900-2"])
            if "commercial" in path.name:
                self.assertEqual(workflow["jobs"]["test"]["strategy"]["max-parallel"], 1)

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
            repos/Cloud/contents/script/ci?ref="$SHA") echo "$PACKAGES" ;;
            *) return 7 ;;
          esac
        }
        """
        for flag, available, packages, result in [
                ("", "true", "true", "true"), ("", "true", "false", "true"),
                ("", "false", "true", "false"), ("disabled", "true", "true", "false"),
                ("", "garbage", "", None), ("", "true", "garbage", None)]:
            with self.subTest(flag=flag, available=available, packages=packages), tempfile.TemporaryDirectory() as root:
                output = Path(root, "output")
                cmd = subprocess.run(["bash", "-c", stub + step["run"]], capture_output=True,
                                     env={"GITHUB_OUTPUT": str(output), "GITHUB_REPOSITORY": "Cloud",
                                          "DEFAULT_BRANCH": "main", "CONTRACTS": flag, "SHA": sha, "PACKAGES": packages,
                                          "AVAILABLE": available, "PATH": os.environ["PATH"]})
                if result is None:
                    self.assertNotEqual(cmd.returncode, 0)
                else:
                    self.assertEqual(cmd.returncode, 0, cmd.stderr)
                    self.assertIn("enabled=" + result, output.read_text())
                    if result == "true":
                        self.assertIn("sha=" + sha, output.read_text())
                        self.assertIn("packages=" + packages, output.read_text())
                    else:
                        self.assertNotIn("packages=true", output.read_text())

    def test_guest_jobs_use_only_trusted_runner_tools_and_no_host_services(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        for name in ("cache-contracts", "presentation-acceptance", "presentation-contracts"):
            with self.subTest(name=name):
                job = workflow["jobs"][name]
                self.assertEqual(job["permissions"], {"actions": "read", "contents": "read"})
                self.assertNotIn("dispatches", str(job))
                self.assertNotIn("request_native_contract", str(job))
                flag = "private_packages" if name == "presentation-contracts" else "private_contracts"
                guard = "needs.verify_test_module_coverage.outputs." + flag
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
                username = "${{ secrets.DOCKER_HUB_USERNAME }}"
                token = "${{ secrets.DOCKER_HUB_ACCESS_TOKEN }}"
                for service in job["services"].values():
                    self.assertEqual(service["credentials"], {"username": username, "password": token})
                self.assertEqual(guest["with"]["registry_user"], username)
                self.assertEqual(guest["with"]["registry_token"], token)
                allowed = ["DOCKER_HUB_USERNAME", "DOCKER_HUB_ACCESS_TOKEN"]
                if name == "presentation-acceptance":
                    allowed.append("SERVICE_READ_TOKEN")
                self.assertCountEqual(re.findall(r"secrets\.(\w+)", str(guest)), allowed)
                if name == "presentation-contracts":
                    self.assertEqual(guest["with"]["phase"], "package")
                    self.assertEqual(guest["with"]["package"], "${{ matrix.package }}")
                    self.assertIn(guard + " != 'true'", job["services"]["redis"]["image"])
                elif name == "cache-contracts":
                    self.assertEqual(guest["with"]["phase"], "${{ matrix.phase }}")
                else:
                    self.assertEqual(guest["with"]["manifest_run_id"], "${{ needs.published_images.outputs.run_id }}")
                    self.assertEqual(guest["with"]["phase"], "presentation")

    def test_package_guests_are_bounded_and_single_use_fallback_keeps_its_services(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        job = workflow["jobs"]["presentation-contracts"]
        self.assertEqual(workflow["jobs"]["verify_test_module_coverage"]["outputs"]["private_packages"],
                         "${{ steps.guest.outputs.packages }}")
        probe = next(step for step in workflow["jobs"]["verify_test_module_coverage"]["steps"]
                     if step.get("id") == "guest")
        self.assertIn('"run_presentation_packages.sh"', probe["run"])
        for flag in ("true", "false", ""):
            context = event_context(workflow)
            context["needs"] = {"verify_test_module_coverage": {"outputs": {"private_packages": flag}}}
            packages = evaluate_expression(job["strategy"]["matrix"]["package"].strip()[3:-2], context)
            self.assertEqual(packages, ["all"] if flag == "true" else
                             ["appflowy-cloud-ai", "appflowy-presentation", "appflowy-ai", "gotrue"])
            for package in packages:
                with self.subTest(flag=flag, package=package):
                    context["matrix"] = {"package": package}
                    def evaluate(field):
                        return evaluate_expression(field.strip()[3:-2], context)
                    private = flag == "true"
                    expected = (["self-hosted", "Linux", "ARM64", "appflowy-docker", "appflowy-docker-host"]
                                if private else ["af-cloud-test-900-2"])
                    self.assertEqual(evaluate(job["runs-on"]), expected)
                    install = next(step for step in job["steps"]
                                   if step.get("name") == "Install presentation test prerequisites")
                    self.assertEqual(evaluate_expression(install["if"], context), not private)
                    self.assertEqual(job["strategy"]["max-parallel"], 2)
                    self.assertEqual(evaluate(job["services"]["postgres"]["image"]),
                                     "" if private else "pgvector/pgvector:pg16")
                    self.assertEqual(evaluate(job["services"]["redis"]["image"]),
                                     "redis:7-alpine" if package == "appflowy-ai" and not private else "")

    def test_architecture_and_single_use_fallback(self):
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
                            self.assertEqual(labels, ["af-cloud-test-900-2"])
                            self.assertTrue(group.startswith("isolated-"))
                        elif name == "presentation-acceptance" and published == "true":
                            self.assertIn("appflowy-docker-amd64", labels)
                            self.assertEqual(group, "private-presentation-framework")
                        else:
                            self.assertIn("appflowy-docker-host", labels)
                            self.assertEqual(group, "private-contract-atom-0")
